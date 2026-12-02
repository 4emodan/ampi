"""Google Calendar, Contacts, Drive, Sheets and Docs over httpx, with one OAuth login (`ampi-tools google-login`).

The login asks for read-only scopes; `--write` adds calendar.events, contacts, spreadsheets, documents and drive.file.
Never the full `drive` scope: Ampi can't move, share or delete the owner's Drive files. Each operation checks the
scopes Google actually granted and says which login is missing. Every id is checked before it goes into a URL (and
quoted there), Drive queries are built from plain text, and every request has a timeout and a size limit.
"""

from __future__ import annotations

import base64
import json
import math
import re
import urllib.parse
from datetime import date, datetime, time as dtime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .gmail import ADDRESS_RE, IGNORABLE, GoogleAuth, normalize_text
from .todoist import ToolError

_S = "https://www.googleapis.com/auth/"
CAL_READ, CAL_EVENTS, CAL_FULL = _S + "calendar.readonly", _S + "calendar.events", _S + "calendar"
CONTACTS_READ, CONTACTS = _S + "contacts.readonly", _S + "contacts"
DRIVE_READ, DRIVE_FILE, DRIVE_FULL = _S + "drive.readonly", _S + "drive.file", _S + "drive"
SHEETS, SHEETS_READ = _S + "spreadsheets", _S + "spreadsheets.readonly"
DOCS, DOCS_READ = _S + "documents", _S + "documents.readonly"
READ_SCOPES = (CAL_READ, CONTACTS_READ, DRIVE_READ)
WRITE_SCOPES = READ_SCOPES + (CAL_EVENTS, CONTACTS, SHEETS, DOCS, DRIVE_FILE)

# service -> (any of these lets it read, any of these lets it change). Drive is never changed (no move/share/delete).
NEEDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "calendar": (frozenset({CAL_READ, CAL_EVENTS, CAL_FULL}), frozenset({CAL_EVENTS, CAL_FULL})),
    "contacts": (frozenset({CONTACTS_READ, CONTACTS}), frozenset({CONTACTS})),
    "drive": (frozenset({DRIVE_READ, DRIVE_FULL}), frozenset()),
    "sheets": (frozenset({DRIVE_READ, DRIVE_FULL, SHEETS, SHEETS_READ}), frozenset({SHEETS})),
    "docs": (frozenset({DRIVE_READ, DRIVE_FULL, DOCS, DOCS_READ}), frozenset({DOCS})),
}
NAMES = {"calendar": "Google Calendar", "contacts": "Google Contacts", "drive": "Google Drive",
         "sheets": "Google Sheets", "docs": "Google Docs"}

CAL_API = "https://www.googleapis.com/calendar/v3"
PEOPLE_API = "https://people.googleapis.com/v1"
DRIVE_API = "https://www.googleapis.com/drive/v3"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
DOCS_API = "https://docs.googleapis.com/v1/documents"
APIS = {CAL_API: "Google Calendar API", PEOPLE_API: "People API", DRIVE_API: "Google Drive API",
        SHEETS_API: "Google Sheets API", DOCS_API: "Google Docs API"}

TIMEOUT = 30
MAX_REPLY = 5_000_000      # one JSON reply (a long Google Doc is big)
MAX_TEXT = 200_000         # text read from a file, a doc or a sheet
MAX_ROWS, MAX_COLS, MAX_CELL, MAX_CELLS_TEXT = 500, 100, 5000, 200_000  # per write
MAX_SPAN_DAYS = 366

NOT_SET_UP = ("Google isn't set up (GOOGLE_CLIENT_ID/SECRET, or the GMAIL_ ones, in /home/ampitools/env, then "
              "`ampi-tools google-login`)")
NOT_CONNECTED = "the owner's Google account isn't connected yet (`ampi-tools google-login` on the server)"
CHANGED = "it was changed after the owner was asked; nothing was done (look again and ask again if still wanted)"

# --- ids and links ---------------------------------------------------------------------------------------------

FILE_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,200}")
CALENDAR_RE = re.compile(r"primary|[A-Za-z0-9._%+#-]{1,200}(@[A-Za-z0-9.-]{1,200})?")
EVENT_RE = re.compile(r"[A-Za-z0-9_]{5,300}")
CONTACT_RE = re.compile(r"(?:people/)?([A-Za-z0-9]{2,60})")
FILE_HOSTS = {"docs.google.com", "drive.google.com"}
CAL_HOSTS = {"calendar.google.com", "www.google.com", "google.com"}
# kind in a docs/drive link -> what it is
LINK_KINDS = {"document": "document", "spreadsheets": "spreadsheet", "presentation": "presentation",
              "file": "file", "folders": "folder", "forms": "form", "drawings": "drawing"}
KIND_WORDS = {"document": "a Google Doc", "spreadsheet": "a Google Sheet", "presentation": "Google Slides",
              "folder": "a Drive folder", "form": "a Google Form", "drawing": "a Google Drawing", "file": "a Drive file"}


def file_ref(v: Any, want: str | None = None) -> str:
    """A Drive/Docs/Sheets id, from a bare id or a docs.google.com / drive.google.com link. `want`: the kind a link must
    be (document, spreadsheet, folder); a link to something else is refused."""
    if not isinstance(v, str) or not v.strip() or len(v) > 2000:
        raise ToolError("give a Google file id or link")
    s = v.strip()
    if FILE_ID_RE.fullmatch(s) or (want == "folder" and s == "root"):
        return s
    u = urllib.parse.urlsplit(s)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or host not in FILE_HOSTS or u.username or u.password or u.port:
        raise ToolError(f"not a Google Drive/Docs/Sheets link or id: {s[:80]!r}")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in s):
        raise ToolError("the link contains spaces or unusual characters")
    kind, fid = None, None
    m = re.match(r"/(document|spreadsheets|presentation|file|forms|drawings)/(?:u/\d{1,2}/)?d/([A-Za-z0-9_-]{10,200})(?:/|$)", u.path)
    if m:
        kind, fid = LINK_KINDS[m[1]], m[2]
    else:
        m = re.match(r"/drive/(?:u/\d{1,2}/)?folders/([A-Za-z0-9_-]{10,200})/?$", u.path)
        if m:
            kind, fid = "folder", m[1]
        elif u.path in ("/open", "/uc", "/file/open"):
            ids = urllib.parse.parse_qs(u.query).get("id") or []
            if len(ids) == 1 and FILE_ID_RE.fullmatch(ids[0]):
                fid = ids[0]
    if not fid:
        raise ToolError(f"can't find a file id in that link: {s[:80]!r}")
    if want and kind and kind != want and not (want == "file" and kind != "folder"):
        raise ToolError(f"that link is {KIND_WORDS.get(kind, kind)}, not {KIND_WORDS.get(want, want)}")
    return fid


def calendar_id(v: Any) -> str:
    if not isinstance(v, str) or not CALENDAR_RE.fullmatch(v.strip()):
        raise ToolError("a calendar id, as `calendar calendars` shows it (or primary)")
    return v.strip()


def event_ref(v: Any) -> dict:
    """{"id", "calendar"}: an event id, or a Google Calendar event link (its eid names the event and, when it's a full
    address, its calendar)."""
    if not isinstance(v, str) or not v.strip() or len(v) > 2000:
        raise ToolError("give an event id or link")
    s = v.strip()
    if EVENT_RE.fullmatch(s):
        return {"id": s, "calendar": None}
    u = urllib.parse.urlsplit(s)
    if u.scheme != "https" or (u.hostname or "").lower() not in CAL_HOSTS or u.username or u.port:
        raise ToolError(f"not a Google Calendar event link or id: {s[:80]!r}")
    eid = (urllib.parse.parse_qs(u.query).get("eid") or [""])[0]
    if not eid:
        m = re.search(r"/(?:eventedit|event)/([A-Za-z0-9_-]{8,600})/?$", u.path)
        eid = m[1] if m else ""
    try:
        raw = base64.urlsafe_b64decode(eid + "=" * (-len(eid) % 4)).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        raw = ""
    parts = raw.split(" ")
    if not eid or not raw or len(parts) > 2 or not EVENT_RE.fullmatch(parts[0]):
        raise ToolError("can't read the event in that link; give its id (from `calendar agenda`)")
    cal = parts[1] if len(parts) == 2 else ""
    # Links shorten some addresses ("…@m"); only a full one is used, otherwise --calendar (or primary) decides.
    ok = bool(cal) and CALENDAR_RE.fullmatch(cal) is not None and "." in cal.partition("@")[2]
    return {"id": parts[0], "calendar": cal if ok else None}


def contact_id(v: Any) -> str:
    """people/cNNN, cNNN, or a contacts.google.com/person/… link → people/…"""
    if not isinstance(v, str) or not v.strip() or len(v) > 300:
        raise ToolError("give a contact id (from `contacts search`)")
    s = v.strip()
    if s.startswith("https://"):
        u = urllib.parse.urlsplit(s)
        m = re.fullmatch(r"/(?:u/\d{1,2}/)?person/([A-Za-z0-9]{2,60})/?", u.path)
        if (u.hostname or "").lower() != "contacts.google.com" or not m:
            raise ToolError("not a Google Contacts link")
        s = m[1]
    m = CONTACT_RE.fullmatch(s)
    if not m:
        raise ToolError(f"bad contact id {s[:60]!r}")
    return f"people/{m[1]}"


SHEET_NAME = r"(?:'(?:[^'\x00-\x1f]|''){1,100}'|[A-Za-z0-9_.]{1,100})"
CELL = r"(?:[A-Za-z]{1,3}[0-9]{0,7}|[0-9]{1,7})"
RANGE_RE = re.compile(rf"(?:{SHEET_NAME}!)?{CELL}(?::{CELL})?|{SHEET_NAME}")
CELL_RE = re.compile(rf"{CELL}(?::{CELL})?")


def a1_range(v: Any) -> str:
    if not isinstance(v, str) or len(v) > 250 or not RANGE_RE.fullmatch(v.strip()):
        raise ToolError("a range like A1:C10, Sheet1!A:D or 'My tab'!A1 (tab names with spaces in single quotes)")
    return v.strip()


def col_number(letters: str) -> int:
    n = 0
    for c in letters.upper():
        n = n * 26 + ord(c) - 64
    return n


def col_letters(n: int) -> str:
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def target_area(cells: str, nrows: int, ncols: int) -> str:
    """The exact cells a write of nrows × ncols starting at the range's first cell covers (A2 + 2×3 → A2:C3)."""
    m = re.fullmatch(r"([A-Za-z]{1,3})([0-9]{1,7})", cells.split(":")[0])
    if not m or int(m[2]) < 1:
        raise ToolError("say which cell to start at, e.g. Sheet1!A2 (a column or row alone isn't enough here)")
    c0, r0 = col_number(m[1]), int(m[2])
    return f"{m[1].upper()}{r0}:{col_letters(c0 + max(ncols, 1) - 1)}{r0 + nrows - 1}"


def first_row(rng: Any) -> int:
    """The row number a range Google returned starts at ('Sheet1'!B5:D9 → 5)."""
    m = re.search(r"!?[A-Za-z]{0,3}([0-9]{1,7})(?::|$)", str(rng or "").rsplit("!", 1)[-1])
    return int(m[1]) if m else 1


def range_tab(rng: str) -> str | None:
    """The tab a range names (None: the first tab)."""
    if "!" in rng:
        name = rng.rsplit("!", 1)[0]
    elif CELL_RE.fullmatch(rng):
        return None
    else:
        name = rng
    return name[1:-1].replace("''", "'") if name.startswith("'") else name


def quote_tab(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def email_list(limit: int):
    def check(v: Any) -> list[str]:
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list) or len(v) > limit:
            raise ToolError(f"at most {limit} email addresses")
        out = []
        for x in v:
            if not isinstance(x, str) or len(x) > 254 or not ADDRESS_RE.fullmatch(x.strip()) or x.strip().count("@") != 1:
                raise ToolError(f"not an email address: {str(x)[:80]!r}")
            out.append(x.strip().lower())
        return list(dict.fromkeys(out))
    return check


PHONE_RE = re.compile(r"\+?[0-9 ().\-/]{3,40}")


def phone_list(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or len(v) > 10:
        raise ToolError("at most 10 phone numbers")
    out = []
    for x in v:
        if not isinstance(x, str) or not PHONE_RE.fullmatch(x.strip()) or sum(c.isdigit() for c in x) < 3:
            raise ToolError(f"not a phone number: {str(x)[:40]!r}")
        out.append(x.strip())
    return list(dict.fromkeys(out))


def rows_value(v: Any) -> list[list]:
    """A JSON list of rows (lists of cells: text, numbers, true/false, null); one flat list is one row. Text is cleaned of
    invisible characters, so what the owner approves is what is written."""
    if isinstance(v, list) and v and not any(isinstance(x, list) for x in v):
        v = [v]
    if not isinstance(v, list) or not 1 <= len(v) <= MAX_ROWS:
        raise ToolError(f"rows: a JSON list of 1-{MAX_ROWS} rows, each a list of cells, e.g. [[\"a\", 1], [\"b\", 2]]")
    out, total = [], 0
    for row in v:
        if not isinstance(row, list) or len(row) > MAX_COLS:
            raise ToolError(f"each row is a list of at most {MAX_COLS} cells")
        cells: list = []
        for c in row:
            if c is None:
                c = ""
            elif isinstance(c, bool):
                pass
            elif isinstance(c, (int, float)):
                if not math.isfinite(c):
                    raise ToolError("cells can't be NaN or infinite")
            elif isinstance(c, str):
                if len(c) > MAX_CELL:
                    raise ToolError(f"a cell has more than {MAX_CELL} characters")
                c = normalize_text(c)
            else:
                raise ToolError("cells are text, numbers, true/false or null")
            total += len(str(c))
            cells.append(c)
        out.append(cells)
    if total > MAX_CELLS_TEXT:
        raise ToolError(f"too much text for one write (at most {MAX_CELLS_TEXT} characters)")
    return out


# --- times ---------------------------------------------------------------------------------------------------

WHEN_RE = re.compile(r"(today|tomorrow|\d{4}-\d{2}-\d{2})(?:[ t](\d{1,2}:\d{2}))?|(\d{1,2}:\d{2})")


def parse_when(v: str, tz: ZoneInfo, now: datetime | None = None, base: date | None = None) -> date | datetime:
    """YYYY-MM-DD (a whole day), YYYY-MM-DD HH:MM, today/tomorrow [HH:MM], HH:MM (on `base`, else today), or ISO with an
    offset. Without an offset, in the owner's time zone."""
    now = (now or datetime.now(tz)).astimezone(tz)
    s = v.strip().lower()
    m = WHEN_RE.fullmatch(s)
    try:
        if m:
            day, t1, t2 = m.groups()
            if t2:
                d, t = base or now.date(), t2
            else:
                d = now.date() if day == "today" else now.date() + timedelta(days=1) if day == "tomorrow" \
                    else date.fromisoformat(day)
                t = t1
            if not t:
                return d
            h, mi = (int(x) for x in t.split(":"))
            return datetime.combine(d, dtime(h, mi), tz)
        dt = datetime.fromisoformat(v.strip().replace(" ", "T"))
    except ValueError:
        raise ToolError(f"can't read the time {v!r}: use YYYY-MM-DD, YYYY-MM-DD HH:MM, today/tomorrow [HH:MM] or HH:MM") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def day_start(d: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, dtime(0, 0), tz)


def span(start: str | None, end: str | None, tz: ZoneInfo, days: int = 7, now: datetime | None = None,
         back: int = 0) -> tuple[datetime, datetime]:
    """A period to look at: from the start of `start` (default: today, minus `back` days) to the end of `end` (a date
    counts as the whole day; default: `days` later)."""
    now = (now or datetime.now(tz)).astimezone(tz)
    a = parse_when(start, tz, now) if start else now.date() - timedelta(days=back)
    a = a if isinstance(a, datetime) else day_start(a, tz)
    if end:
        b = parse_when(end, tz, now, base=a.date())
        b = b if isinstance(b, datetime) else day_start(b + timedelta(days=1), tz)
    elif start:
        b = a + timedelta(days=days)
    else:
        b = day_start(now.date() + timedelta(days=days), tz)
    if b <= a:
        raise ToolError("the end must be after the start")
    if b - a > timedelta(days=MAX_SPAN_DAYS):
        raise ToolError(f"at most {MAX_SPAN_DAYS} days at once")
    return a, b


def rfc3339(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def event_time(t: date | datetime, tz: ZoneInfo) -> dict:
    if isinstance(t, datetime):
        return {"dateTime": rfc3339(t), "timeZone": tz.key}
    return {"date": t.isoformat()}


def event_times(start: str, end: str | None, tz: ZoneInfo, now: datetime | None = None) -> tuple[dict, dict]:
    """New start/end bodies. A date is an all-day event (END inclusive); a time ends an hour later unless END is given
    (HH:MM: the same day)."""
    a = parse_when(start, tz, now)
    if isinstance(a, datetime):
        b = parse_when(end, tz, now, base=a.astimezone(tz).date()) if end else a + timedelta(hours=1)
        if not isinstance(b, datetime):
            raise ToolError("the start has a time, so the end needs one too (or give both as dates for all-day)")
    else:
        b = parse_when(end, tz, now, base=a) if end else a
        if isinstance(b, datetime):
            raise ToolError("the start is a date (all day), so the end must be a date too")
        b = b + timedelta(days=1)  # Google's end date is exclusive
    if b <= a:
        raise ToolError("the end must be after the start")
    if b - a > timedelta(days=MAX_SPAN_DAYS):
        raise ToolError("an event can't be longer than a year")
    return event_time(a, tz), event_time(b, tz)


def read_time(t: Any, tz: ZoneInfo) -> date | datetime | None:
    if not isinstance(t, dict):
        return None
    try:
        if t.get("dateTime"):
            dt = datetime.fromisoformat(str(t["dateTime"]).replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).astimezone(tz)
        if t.get("date"):
            return date.fromisoformat(str(t["date"]))
    except ValueError:
        return None
    return None


def when_text(start: Any, end: Any, tz: ZoneInfo) -> str:
    """'Tue 2026-12-08 10:00–11:00', 'Tue 2026-12-08 (all day)', in the owner's time zone."""
    a, b = read_time(start, tz), read_time(end, tz)
    if a is None:
        return "?"
    if not isinstance(a, datetime):
        last = (b - timedelta(days=1)) if isinstance(b, date) and not isinstance(b, datetime) else a
        if last > a:
            return f"{a:%a %Y-%m-%d} – {last:%a %Y-%m-%d} (all day)"
        return f"{a:%a %Y-%m-%d} (all day)"
    if not isinstance(b, datetime):
        return f"{a:%a %Y-%m-%d %H:%M}"
    if b.date() == a.date():
        return f"{a:%a %Y-%m-%d %H:%M}–{b:%H:%M}"
    return f"{a:%a %Y-%m-%d %H:%M} – {b:%a %Y-%m-%d %H:%M}"


# --- text ------------------------------------------------------------------------------------------------------


def one_line(s: Any, limit: int = 300) -> str:
    s = IGNORABLE.sub("", re.sub(r"\s+", " ", str(s or ""))).strip()
    return s if len(s) <= limit else s[:limit] + "…"


def block(s: Any, limit: int = 20_000) -> str:
    """Multi-line text from Google, invisible characters removed, cut at `limit`."""
    s = IGNORABLE.sub("", str(s or "")).replace("\r\n", "\n").replace("\r", "\n").strip()
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s if len(s) <= limit else s[:limit] + f"\n[... cut, {len(s) - limit} more characters]"


def clean_input(s: str) -> str:
    """Text the owner approves and Google stores: no invisible or look-alike characters."""
    return normalize_text(s)


def size_text(n: Any) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return f"{n} B" if n < 1024 else f"{n // 1024} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def drive_literal(text: str) -> str:
    """Plain text as a Drive query string literal: backslashes and quotes escaped, so it can't end the literal and add
    query terms of its own."""
    s = one_line(text, 10_000)
    if not s or len(s) > 200:
        raise ToolError("search text: 1-200 characters")
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def drive_search_query(text: str) -> str:
    lit = drive_literal(text)
    return f"(name contains {lit} or fullText contains {lit}) and trashed = false"


def drive_folder_query(folder: str) -> str:
    if folder != "root" and not FILE_ID_RE.fullmatch(folder):
        raise ToolError("bad folder id")
    return f"'{folder}' in parents and trashed = false"


def doc_text(doc: dict) -> str:
    """The text of a Google Doc (its first tab): paragraphs, and tables as rows of cells joined by |."""
    out: list[str] = []

    def elements(content: list) -> None:
        for el in content or []:
            if not isinstance(el, dict):
                continue
            if isinstance(el.get("paragraph"), dict):
                out.append("".join(str((e.get("textRun") or {}).get("content") or "")
                                   for e in el["paragraph"].get("elements") or [] if isinstance(e, dict)))
            elif isinstance(el.get("table"), dict):
                for row in el["table"].get("tableRows") or []:
                    cells = []
                    for cell in (row or {}).get("tableCells") or []:
                        before = len(out)
                        elements((cell or {}).get("content") or [])
                        cells.append(" ".join(x.strip() for x in out[before:] if x.strip()))
                        del out[before:]
                    out.append(" | ".join(cells) + "\n")
            elif isinstance(el.get("tableOfContents"), dict):
                elements(el["tableOfContents"].get("content") or [])
            if sum(len(x) for x in out) > MAX_TEXT * 2:
                return

    elements((doc.get("body") or {}).get("content") or [])
    return "".join(out)


def google_error(status: int, raw: bytes, url: str) -> str:
    api = next((name for base, name in APIS.items() if url.startswith(base)), "Google")
    try:
        err = json.loads(raw or b"{}").get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    if not isinstance(err, dict):
        err = {"message": str(err)}
    msg = one_line(err.get("message"), 200)
    reasons = {str(e.get("reason")) for e in err.get("errors") or [] if isinstance(e, dict)}
    reasons |= {str(d.get("reason")) for d in err.get("details") or [] if isinstance(d, dict)}
    st = str(err.get("status") or "")
    low = msg.lower()
    if status == 401:
        return "the Google login expired or was revoked; the owner logs in again: `ampi-tools google-login` on the server"
    if reasons & {"accessNotConfigured", "SERVICE_DISABLED"} or "has not been used in project" in low or "is disabled" in low:
        return f"the {api} isn't enabled in the owner's Google Cloud project (docs/SETUP.md 8b-4)"
    if reasons & {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"} or "insufficient authentication scopes" in low:
        return ("the Google login doesn't allow this; the owner logs in again on the server: `ampi-tools google-login` "
                "(`--write` for changes)")
    if status == 412 or reasons & {"conditionNotMet"} or (st == "FAILED_PRECONDITION" and "etag" in low):
        return CHANGED
    if status == 404:
        return f"{api}: not found (or the owner's account can't see it)"
    if status == 429 or reasons & {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}:
        return f"{api} says too many requests; try again in a minute"
    if status == 403:
        return f"{api}: no access" + (f" ({msg})" if msg else "")
    return f"{api} error {status}" + (f": {msg}" if msg else "")


def _q(part: str) -> str:
    return urllib.parse.quote(part, safe="")


class Google:
    def __init__(self, auth: GoogleAuth | None, client: httpx.AsyncClient, tz: ZoneInfo | None = None):
        self.auth = auth
        self._client = client
        self.tz = tz or ZoneInfo("UTC")
        self._warm = False

    # --- access -----------------------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return bool(self.auth and self.auth.configured())

    def granted(self) -> set[str]:
        return self.auth.scopes() if self.connected else set()

    def can(self, service: str, write: bool = False) -> bool:
        read, change = NEEDS[service]
        return bool(self.granted() & (change if write else read))

    def require(self, service: str, write: bool = False) -> None:
        if self.auth is None:
            raise ToolError(NOT_SET_UP)
        if not self.auth.configured():
            raise ToolError(NOT_CONNECTED)
        if self.can(service, write):
            return
        if write:
            raise ToolError(f"changing {NAMES[service]} needs write access: the owner logs in again with "
                            "`ampi-tools google-login --write` on the server")
        raise ToolError(f"the Google login doesn't include {NAMES[service]} (a permission was unticked, or it was "
                        "given before); the owner logs in again: `ampi-tools google-login` on the server")

    def status(self) -> str:
        if self.auth is None:
            return "not set up (no OAuth client)"
        if not self.auth.configured():
            return "not connected (ampi-tools google-login)"
        parts = []
        for svc in NEEDS:
            name = NAMES[svc].removeprefix("Google ")
            if self.can(svc, True):
                parts.append(f"{name} read+write")
            elif self.can(svc):
                parts.append(f"{name} read")
        return "connected: " + (", ".join(parts) or "no usable permissions")

    # --- HTTP -------------------------------------------------------------------------------------------------

    async def call(self, method: str, url: str, *, params: dict | None = None, body: Any = None,
                   headers: dict | None = None, raw: bool = False, limit: int = MAX_REPLY) -> Any:
        """One request. JSON → dict; raw=True → (bytes, cut) with at most `limit` bytes kept."""
        if not url.startswith(tuple(APIS)) or any(c in url for c in "\r\n\t #?"):
            raise ToolError("refusing an odd Google URL")
        if self.auth is None:
            raise ToolError(NOT_SET_UP)
        h = {"Authorization": f"Bearer {await self.auth.token()}", **(headers or {})}
        buf, cut, status = bytearray(), False, 0
        try:
            async with self._client.stream(method, url, params=params, json=body, headers=h, timeout=TIMEOUT) as resp:
                status = resp.status_code
                async for chunk in resp.aiter_bytes(65536):
                    buf += chunk
                    if len(buf) > limit:
                        if raw and status < 300:
                            cut = True
                            break
                        raise ToolError("Google sent more than expected")
        except httpx.TransportError as e:
            raise ToolError(f"Google unreachable ({type(e).__name__})") from None
        if status == 401 and self.auth is not None:
            self.auth._access = None
        if status >= 400:
            raise ToolError(google_error(status, bytes(buf[:100_000]), url))
        if raw:
            return bytes(buf[:limit]), cut
        if not buf:
            return {}
        try:
            data = json.loads(buf)
        except ValueError:
            raise ToolError(f"Google sent an unexpected reply (HTTP {status})") from None
        return data if isinstance(data, dict) else {}

    # --- Calendar ---------------------------------------------------------------------------------------------

    def _cal(self, *parts: str) -> str:
        return CAL_API + "".join("/" + _q(p) for p in parts)

    async def calendars(self) -> list[dict]:
        data = await self.call("GET", self._cal("users", "me", "calendarList"), params={"maxResults": 250})
        return [c for c in data.get("items") or [] if isinstance(c, dict)]

    async def calendar(self, cid: str) -> dict:
        return await self.call("GET", self._cal("calendars", cid))

    async def events(self, cid: str, start: datetime, end: datetime, query: str | None = None,
                     limit: int = 50) -> list[dict]:
        out: list[dict] = []
        token = None
        while len(out) < limit:
            params = {"timeMin": rfc3339(start), "timeMax": rfc3339(end), "singleEvents": "true",
                      "orderBy": "startTime", "maxResults": min(250, limit - len(out)), "timeZone": self.tz.key}
            if query:
                params["q"] = query
            if token:
                params["pageToken"] = token
            data = await self.call("GET", self._cal("calendars", cid, "events"), params=params)
            out += [e for e in data.get("items") or [] if isinstance(e, dict)]
            token = data.get("nextPageToken")
            if not token or not isinstance(token, str) or len(token) > 2000:
                break
        return out[:limit]

    async def event(self, cid: str, eid: str) -> dict:
        return await self.call("GET", self._cal("calendars", cid, "events", eid), params={"timeZone": self.tz.key})

    async def freebusy(self, cid: str, start: datetime, end: datetime) -> list[dict]:
        data = await self.call("POST", CAL_API + "/freeBusy", body={
            "timeMin": rfc3339(start), "timeMax": rfc3339(end), "timeZone": self.tz.key, "items": [{"id": cid}]})
        cal = (data.get("calendars") or {}).get(cid) or {}
        if cal.get("errors"):
            raise ToolError(f"Google Calendar can't tell when {cid} is busy ({one_line(cal['errors'], 120)})")
        return [b for b in cal.get("busy") or [] if isinstance(b, dict)]

    async def insert_event(self, cid: str, body: dict, notify: bool) -> dict:
        return await self.call("POST", self._cal("calendars", cid, "events"), body=body,
                               params={"sendUpdates": "all" if notify else "none"})

    async def patch_event(self, cid: str, eid: str, body: dict, etag: str, notify: bool) -> dict:
        return await self.call("PATCH", self._cal("calendars", cid, "events", eid), body=body,
                               params={"sendUpdates": "all" if notify else "none"}, headers={"If-Match": etag})

    async def delete_event(self, cid: str, eid: str, etag: str, notify: bool) -> None:
        await self.call("DELETE", self._cal("calendars", cid, "events", eid),
                        params={"sendUpdates": "all" if notify else "none"}, headers={"If-Match": etag})

    # --- Contacts (People API) --------------------------------------------------------------------------------

    PERSON_FIELDS = "names,emailAddresses,phoneNumbers,organizations,biographies,addresses,birthdays,urls"

    async def search_contacts(self, query: str, limit: int = 20) -> list[dict]:
        if not self._warm:  # Google asks for one empty search first, to fill its cache
            await self.call("GET", PEOPLE_API + "/people:searchContacts", params={"query": "", "readMask": "names"})
            self._warm = True
        data = await self.call("GET", PEOPLE_API + "/people:searchContacts", params={
            "query": query, "pageSize": min(limit, 30), "readMask": "names,emailAddresses,phoneNumbers,organizations"})
        return [r.get("person") for r in data.get("results") or [] if isinstance(r, dict) and isinstance(r.get("person"), dict)]

    async def person(self, rid: str) -> dict:
        return await self.call("GET", f"{PEOPLE_API}/{rid}", params={"personFields": self.PERSON_FIELDS})

    async def create_contact(self, body: dict) -> dict:
        return await self.call("POST", PEOPLE_API + "/people:createContact", body=body,
                               params={"personFields": "names,emailAddresses,phoneNumbers"})

    async def update_contact(self, rid: str, body: dict, fields: list[str]) -> dict:
        return await self.call("PATCH", f"{PEOPLE_API}/{rid}:updateContact", body=body,
                               params={"updatePersonFields": ",".join(fields),
                                       "personFields": "names,emailAddresses,phoneNumbers"})

    # --- Drive ------------------------------------------------------------------------------------------------

    FILE_FIELDS = "id,name,mimeType,size,modifiedTime,createdTime,owners(displayName),webViewLink,shared,starred"

    async def files(self, q: str, limit: int, order: str | None = None) -> list[dict]:
        params = {"q": q, "pageSize": min(limit, 100), "fields": f"files({self.FILE_FIELDS})",
                  "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        if order:
            params["orderBy"] = order
        data = await self.call("GET", DRIVE_API + "/files", params=params)
        return [f for f in data.get("files") or [] if isinstance(f, dict)][:limit]

    async def file(self, fid: str) -> dict:
        return await self.call("GET", f"{DRIVE_API}/files/{_q(fid)}", params={
            "fields": self.FILE_FIELDS + ",description,parents,lastModifyingUser(displayName)", "supportsAllDrives": "true"})

    async def export(self, fid: str, mime: str) -> tuple[bytes, bool]:
        return await self.call("GET", f"{DRIVE_API}/files/{_q(fid)}/export", params={"mimeType": mime},
                               raw=True, limit=MAX_TEXT)

    async def media(self, fid: str) -> tuple[bytes, bool]:
        return await self.call("GET", f"{DRIVE_API}/files/{_q(fid)}", params={"alt": "media", "supportsAllDrives": "true"},
                               raw=True, limit=MAX_TEXT)

    # --- Sheets -----------------------------------------------------------------------------------------------

    async def spreadsheet(self, sid: str) -> dict:
        return await self.call("GET", f"{SHEETS_API}/{_q(sid)}", params={
            "fields": "spreadsheetId,spreadsheetUrl,properties.title,"
                      "sheets.properties(sheetId,title,index,gridProperties(rowCount,columnCount))"})

    async def values(self, sid: str, rng: str) -> dict:
        return await self.call("GET", f"{SHEETS_API}/{_q(sid)}/values/{_q(rng)}",
                               params={"majorDimension": "ROWS", "valueRenderOption": "FORMATTED_VALUE"})

    async def append_rows(self, sid: str, rng: str, rows: list[list]) -> dict:
        # RAW: text is stored as written; a cell starting with "=" is not run as a formula (no IMPORTDATA etc.).
        return await self.call("POST", f"{SHEETS_API}/{_q(sid)}/values/{_q(rng)}:append", params={
            "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            body={"range": rng, "majorDimension": "ROWS", "values": rows})

    async def update_rows(self, sid: str, rng: str, rows: list[list]) -> dict:
        return await self.call("PUT", f"{SHEETS_API}/{_q(sid)}/values/{_q(rng)}", params={"valueInputOption": "RAW"},
                               body={"range": rng, "majorDimension": "ROWS", "values": rows})

    async def create_spreadsheet(self, title: str) -> dict:
        return await self.call("POST", SHEETS_API, body={"properties": {"title": title}})

    # --- Docs -------------------------------------------------------------------------------------------------

    async def document(self, did: str, fields: str | None = None) -> dict:
        return await self.call("GET", f"{DOCS_API}/{_q(did)}", params={"fields": fields} if fields else None)

    async def create_document(self, title: str) -> dict:
        return await self.call("POST", DOCS_API, body={"title": title})

    async def doc_update(self, did: str, requests: list[dict]) -> dict:
        return await self.call("POST", f"{DOCS_API}/{_q(did)}:batchUpdate", body={"requests": requests})
