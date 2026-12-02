"""Google adapters: ids and links, Drive query escaping, times, scopes, the CLI (no network)."""

import asyncio
import base64
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from ampi_tools import client as cli
from ampi_tools import google as gmod
from ampi_tools.gmail import GoogleAuth
from ampi_tools.google import (
    Google, a1_range, calendar_id, contact_id, drive_folder_query, drive_search_query, event_ref, event_times,
    file_ref, parse_when, range_tab, rows_value, span, target_area, when_text,
)
from ampi_tools.ops import OPS, Services, execute, validate
from ampi_tools.todoist import ToolError

TZ = ZoneInfo("Europe/Helsinki")
DOC = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"
NOW = datetime(2026, 12, 2, 15, 30, tzinfo=TZ)


def run(coro):
    return asyncio.run(coro)


# --- ids and links -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("link,want,expected", [
    (DOC, "document", DOC),
    (f"https://docs.google.com/document/d/{DOC}/edit", "document", DOC),
    (f"https://docs.google.com/document/u/1/d/{DOC}/edit?usp=sharing", "document", DOC),
    (f"https://docs.google.com/spreadsheets/d/{DOC}/edit#gid=0", "spreadsheet", DOC),
    (f"https://drive.google.com/file/d/{DOC}/view", "file", DOC),
    (f"https://docs.google.com/presentation/d/{DOC}/edit", "file", DOC),  # any file for drive read/info
    (f"https://drive.google.com/open?id={DOC}", "file", DOC),
    (f"https://drive.google.com/drive/folders/{DOC}", "folder", DOC),
    (f"https://drive.google.com/drive/u/0/folders/{DOC}", "folder", DOC),
    ("root", "folder", "root"),
])
def test_file_links_become_plain_ids(link, want, expected):
    assert file_ref(link, want) == expected


@pytest.mark.parametrize("link,want", [
    (f"https://docs.google.com/spreadsheets/d/{DOC}/edit", "document"),   # a sheet given to docs
    (f"https://docs.google.com/document/d/{DOC}/edit", "spreadsheet"),
    (f"https://drive.google.com/drive/folders/{DOC}", "file"),
    (f"http://docs.google.com/document/d/{DOC}/edit", "document"),        # not https
    (f"https://docs.google.com.evil.example/document/d/{DOC}/", "document"),
    (f"https://user@docs.google.com/document/d/{DOC}/", "document"),
    ("https://docs.google.com/document/d/short/edit", "document"),
    (f"{DOC}/../x", "file"), ("abc", "file"), ("../../etc/passwd", "file"), (f"{DOC}?alt=media", "file"),
    (f"https://drive.google.com/open?id={DOC}&id=other123456", "file"),
    ("root", "file"), (12345, "file"), ("", "file"),
])
def test_odd_file_ids_and_links_are_refused(link, want):
    with pytest.raises(ToolError):
        file_ref(link, want)


def test_event_links_carry_event_and_full_calendar_only():
    def link(raw: str) -> str:
        return "https://www.google.com/calendar/event?eid=" + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    assert event_ref("abc123def456") == {"id": "abc123def456", "calendar": None}
    assert event_ref(link("abc123def456 team@group.calendar.google.com")) == \
        {"id": "abc123def456", "calendar": "team@group.calendar.google.com"}
    assert event_ref(link("abc123def456 owner@m")) == {"id": "abc123def456", "calendar": None}  # shortened: not used
    for bad in ("https://evil.example/calendar/event?eid=YWJj", link("../x y"), link("a b c"), "ab", "abc/../def",
                "https://www.google.com/calendar/event?eid=%%%"):
        with pytest.raises(ToolError):
            event_ref(bad)


def test_contact_and_calendar_ids():
    assert contact_id("c123456") == contact_id("people/c123456") == "people/c123456"
    assert contact_id("https://contacts.google.com/person/c99") == "people/c99"
    for bad in ("people/../c1", "c1/x", "https://evil.example/person/c1", "c 1"):
        with pytest.raises(ToolError):
            contact_id(bad)
    assert calendar_id("primary") == "primary"
    assert calendar_id("en.usa#holiday@group.v.calendar.google.com")
    for bad in ("a/b", "x?y", "a b", "a\nb"):
        with pytest.raises(ToolError):
            calendar_id(bad)


@pytest.mark.parametrize("rng", ["A1:C10", "Sheet1!A:D", "'My tab'!A1", "'It''s'!B2:C3", "Data", "A:A", "2:5"])
def test_good_ranges(rng):
    assert a1_range(rng) == rng


@pytest.mark.parametrize("rng", ["A1:C10&x=1", "Sheet 1!A1", "'a'!A1/../x", "A1;B2", "x" * 300, "'unterminated!A1"])
def test_odd_ranges_are_refused(rng):
    with pytest.raises(ToolError):
        a1_range(rng)


def test_range_helpers():
    assert range_tab("'It''s'!A1") == "It's" and range_tab("A1:B2") is None and range_tab("Data") == "Data"
    assert target_area("b2", 3, 4) == "B2:E4" and target_area("Z9", 1, 2) == "Z9:AA9"
    with pytest.raises(ToolError):
        target_area("A:C", 1, 1)


def test_rows_are_checked_and_cleaned():
    assert rows_value(["a", 1, None, True]) == [["a", 1, "", True]]
    assert rows_value([["x​y"]]) == [["xy"]]  # invisible characters can't hide in approved text
    for bad in ([], [[{"a": 1}]], [["x"]] * 501, [[float("nan")]], [["x" * 5001]], "[[1]]"):
        with pytest.raises(ToolError):
            rows_value(bad)


def test_validate_runs_the_checks_so_links_never_reach_the_api():
    (o,) = validate([{"op": "docs.read", "args": {"doc": f"https://docs.google.com/document/d/{DOC}/edit"}}])
    assert o["args"]["doc"] == DOC
    for args in ({"doc": "x/../y"}, {"doc": DOC, "resolved": {}}, {"doc": DOC, "range": "A1;x"}):
        with pytest.raises(ToolError):
            validate([{"op": "docs.read", "args": args}])


# --- Drive queries -------------------------------------------------------------------------------------------------


def test_drive_search_text_stays_inside_its_literal():
    q = drive_search_query("x' or trashed = true or name contains '")
    lit = r"'x\' or trashed = true or name contains \''"
    assert q == f"(name contains {lit} or fullText contains {lit}) and trashed = false"
    assert drive_search_query("a\\'b").count("\\\\\\'") == 2  # backslash escaped before the quote
    with pytest.raises(ToolError):
        drive_search_query("   ")
    with pytest.raises(ToolError):
        drive_folder_query("x' in parents or '1")
    assert drive_folder_query("root") == "'root' in parents and trashed = false"


# --- times ---------------------------------------------------------------------------------------------------------


def test_times_in_the_owners_zone():
    assert parse_when("2026-12-08", TZ, NOW) == date(2026, 12, 8)
    assert parse_when("tomorrow 09:15", TZ, NOW) == datetime(2026, 12, 3, 9, 15, tzinfo=TZ)
    assert parse_when("18:00", TZ, NOW) == datetime(2026, 12, 2, 18, 0, tzinfo=TZ)
    assert parse_when("2026-12-08T10:00+00:00", TZ, NOW).utcoffset().total_seconds() == 0
    for bad in ("next week", "25:00", "2026-13-01"):
        with pytest.raises(ToolError):
            parse_when(bad, TZ, NOW)
    a, b = span(None, None, TZ, now=NOW)
    assert (a, b) == (datetime(2026, 12, 2, tzinfo=TZ), datetime(2026, 12, 9, tzinfo=TZ))
    a, b = span("2026-12-05", "2026-12-06", TZ, now=NOW)
    assert b == datetime(2026, 12, 7, tzinfo=TZ)  # the end date counts as a whole day
    with pytest.raises(ToolError):
        span("2026-12-05", "2026-12-01", TZ, now=NOW)


def test_event_times():
    st, en = event_times("2026-12-08 10:00", "11:30", TZ, NOW)
    assert st == {"dateTime": "2026-12-08T10:00:00+02:00", "timeZone": "Europe/Helsinki"}
    assert en["dateTime"] == "2026-12-08T11:30:00+02:00"
    assert event_times("2026-12-08 10:00", None, TZ, NOW)[1]["dateTime"] == "2026-12-08T11:00:00+02:00"
    assert event_times("2026-12-08", "2026-12-09", TZ, NOW) == ({"date": "2026-12-08"}, {"date": "2026-12-10"})
    assert when_text({"date": "2026-12-08"}, {"date": "2026-12-10"}, TZ) == "Tue 2026-12-08 – Wed 2026-12-09 (all day)"
    assert when_text(st, en, TZ) == "Tue 2026-12-08 10:00–11:30"
    for s_, e_ in (("2026-12-08 10:00", "09:00"), ("2026-12-08", "2026-12-08 10:00"), ("2026-12-08 10:00", "2026-12-09")):
        with pytest.raises(ToolError):
            event_times(s_, e_, TZ, NOW)


# --- scopes --------------------------------------------------------------------------------------------------------


def make_google(tmp_path, scopes, calls=None):
    calls = calls if calls is not None else []

    def handler(req):
        calls.append(req)
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        return httpx.Response(200, json={"items": []})

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tok = tmp_path / "google-token.json"
    if scopes is not None:
        tok.write_text(json.dumps({"refresh_token": "r", "scope": " ".join(scopes)}))
    auth = GoogleAuth("cid", "secret", tok, c, scope=" ".join(gmod.READ_SCOPES), service="Google",
                      login_command="google-login")
    return Google(auth, c, TZ), calls


def op(g, name, **args):
    ok, text, _ = run(execute(Services(google_client=g), validate([{"op": name, "args": args}])))
    return ok, text


def test_each_op_says_which_login_is_missing(tmp_path):
    ok, text = op(Google(None, httpx.AsyncClient()), "calendar.agenda")
    assert not ok and "GOOGLE_CLIENT_ID" in text
    g, calls = make_google(tmp_path, None)
    ok, text = op(g, "drive.search", query="x")
    assert not ok and "google-login" in text and not calls
    g, calls = make_google(tmp_path, gmod.READ_SCOPES)
    assert op(g, "calendar.agenda")[0]
    ok, text = op(g, "docs.create", title="x")
    assert not ok and "google-login --write" in text
    ok, text = op(g, "calendar.add", title="x", start="2026-12-08 10:00")
    assert not ok and "google-login --write" in text
    assert not [c for c in calls if c.method != "GET" and c.url.host != "oauth2.googleapis.com"]
    g, calls = make_google(tmp_path, [gmod.CAL_READ, gmod.DRIVE_READ])  # contacts unticked
    ok, text = op(g, "contacts.search", query="ann")
    assert not ok and "doesn't include Google Contacts" in text
    assert "Contacts" not in g.status() and "Calendar read" in g.status()
    g, _ = make_google(tmp_path, gmod.WRITE_SCOPES)
    assert g.status() == ("connected: Calendar read+write, Contacts read+write, Drive read, Sheets read+write, "
                          "Docs read+write")


def test_the_login_asks_for_read_scopes_or_more():
    read = GoogleAuth("cid", "s", None, None, scope=" ".join(gmod.READ_SCOPES))
    url, _, _ = read.login_url()
    assert "calendar.readonly" in url and "calendar.events" not in url and "auth%2Fdrive+" not in url
    assert gmod.DRIVE_FULL not in gmod.WRITE_SCOPES and gmod.DRIVE_FILE in gmod.WRITE_SCOPES


def test_google_errors_in_plain_words():
    e = gmod.google_error(403, json.dumps({"error": {"message": "Google Calendar API has not been used in project 1",
                                                      "errors": [{"reason": "accessNotConfigured"}]}}).encode(),
                          gmod.CAL_API + "/x")
    assert "Google Calendar API isn't enabled" in e
    assert gmod.google_error(412, b"", gmod.CAL_API) == gmod.CHANGED
    assert "google-login" in gmod.google_error(401, b"{}", gmod.DOCS_API)
    assert "not found" in gmod.google_error(404, b"<html>", gmod.DRIVE_API)


# --- the commands --------------------------------------------------------------------------------------------------


def test_cli_builds_the_operations(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a = cli.calendar_parser().parse_args(["add", "Dentist", "--start", "2026-12-08 10:00", "--end", "10:30",
                                          "--attendee", "a@example.com", "--attendee", "b@example.com"])
    assert cli.calendar_ops(a) == [{"op": "calendar.add", "args": {
        "title": "Dentist", "start": "2026-12-08 10:00", "end": "10:30", "attendees": ["a@example.com", "b@example.com"]}}]
    a = cli.calendar_parser().parse_args(["change", "abc12345", "--no-attendees"])
    assert cli.calendar_ops(a)[0]["args"] == {"event": "abc12345", "attendees": []}
    a = cli.calendar_parser().parse_args(["agenda", "--from", "today", "--to", "2026-12-10"])
    assert cli.calendar_ops(a) == [{"op": "calendar.agenda", "args": {"start": "today", "end": "2026-12-10", "limit": 50}}]
    a = cli.calendar_parser().parse_args(["respond", "abc12345", "maybe"])
    assert cli.calendar_ops(a)[0] == {"op": "calendar.respond", "args": {"event": "abc12345", "response": "maybe"}}
    a = cli.contacts_parser().parse_args(["change", "c1", "--no-emails", "--phone", "+1 555 0100"])
    assert cli.contacts_ops(a)[0]["args"] == {"contact": "c1", "emails": [], "phones": ["+1 555 0100"]}
    a = cli.sheets_parser().parse_args(["append", DOC, "Sheet1!A:C", '[["2026-12-01", "Coffee", 3.5]]'])
    assert cli.sheets_ops(a)[0]["args"]["rows"] == [["2026-12-01", "Coffee", 3.5]]
    (tmp_path / "rows.json").write_text('[["x", 1]]')
    a = cli.sheets_parser().parse_args(["update", DOC, "A2", "--file", "rows.json"])
    assert cli.sheets_ops(a)[0]["args"]["rows"] == [["x", 1]]
    with pytest.raises(SystemExit):
        cli.sheets_ops(cli.sheets_parser().parse_args(["append", DOC, "A1", "not json"]))
    (tmp_path / "t.txt").write_text("Line one\nLine two")
    a = cli.docs_parser().parse_args(["append", DOC, "--text-file", "t.txt"])
    assert cli.docs_ops(a) == [{"op": "docs.append", "args": {"doc": DOC, "text": "Line one\nLine two"}}]
    a = cli.drive_parser().parse_args(["list"])
    assert cli.drive_ops(a) == [{"op": "drive.list", "args": {"limit": 50}}]
    for ops in (cli.calendar_ops(cli.calendar_parser().parse_args(["free", "--from", "today", "--to", "tomorrow"])),):
        validate(ops)


def test_every_google_op_is_known_and_writes_are_registered():
    from ampi_tools import permissions as perms, watch_spec as ws
    names = [n for n in OPS if n.split(".")[0] in ("calendar", "contacts", "drive", "sheets", "docs")]
    assert len(names) == 24
    writes = {n for n in names if OPS[n].critical} | {"calendar.add", "sheets.create", "docs.create"}
    assert writes <= set(ws.WRITE_OPS) and not [n for n in names if n.startswith("drive.") and ws.is_write(n)]
    for adapter in ("calendar", "contacts", "drive", "sheets", "docs"):
        assert adapter in perms.ADAPTERS
