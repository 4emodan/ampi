"""Google Calendar, Contacts, Drive, Sheets and Docs operations (registered into ops.OPS when ops.py loads).

Reads never ask. A new event without guests, a new doc and a new spreadsheet are safe: only the owner sees them.
Whatever emails other people (invitations, changes, cancellations, answers to invitations) or changes what the owner
already has (contacts, cells, a doc's text) waits for the owner's approval. Those are resolved before anyone decides
(ops.PRE_RESOLVE): the event as it is now and its etag, the spreadsheet's title and tab, the cells being overwritten,
the doc's title; so the card says exactly what will change. Calendar and contact changes send that etag back, and
Google refuses them if the thing changed in between; cell overwrites read the cells again first.

Text from Google (event titles and descriptions, file names, doc and sheet contents, contact notes) can be written by
other people: every reply marks it as data.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .google import (
    CHANGED, FILE_ID_RE, MAX_TEXT, NOT_SET_UP, Google, a1_range, block, calendar_id, clean_input, contact_id,
    doc_text, drive_folder_query, drive_search_query, email_list, event_ref, event_time, event_times, file_ref,
    first_row, one_line, parse_when, phone_list, quote_tab, range_tab, read_time, rows_value, size_text, span,
    target_area, when_text,
)
from .maps import untrusted
from .ops import FIELDS, OPS, PRE_RESOLVE, REACHES_OTHERS, Op, Result, Services, _choice, _q as qt, _text, clean, \
    clean_block, need
from .todoist import ToolError

CAL_SOURCE = "from Google Calendar; titles, places and descriptions can be written by whoever sent an invitation"
RSVP = {"yes": "accepted", "no": "declined", "maybe": "tentative"}
RSVP_WORDS = {"accepted": "going", "declined": "not going", "tentative": "maybe", "needsAction": "no answer yet"}


def _time(v: Any) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > 40 or "\n" in v:
        raise ToolError("a time: YYYY-MM-DD, YYYY-MM-DD HH:MM, today/tomorrow [HH:MM] or HH:MM")
    return v.strip()


FIELDS.update({
    "calendar": calendar_id, "event": event_ref, "start": _time, "end": _time,
    "title": _text(300, True), "location": _text(500, True), "attendees": email_list(50),
    "response": _choice("yes", "no", "maybe"), "emails": email_list(10), "phones": phone_list,
    "notes": _text(5000, False), "contact": contact_id,
    "file": lambda v: file_ref(v, "file"), "folder": lambda v: file_ref(v, "folder"),
    "doc": lambda v: file_ref(v, "document"), "spreadsheet": lambda v: file_ref(v, "spreadsheet"),
    "range": a1_range, "rows": rows_value,
})


def gg(s: Services, service: str, write: bool = False) -> Google:
    g = getattr(s, "google_client", None)
    if g is None:
        raise ToolError(NOT_SET_UP)
    g.require(service, write)
    return g


def _tz(s: Services) -> ZoneInfo:
    g = getattr(s, "google_client", None)
    return g.tz if g is not None else ZoneInfo("UTC")


async def _resolved(s: Services, a: dict, resolve: Callable[[Services, dict], Awaitable[dict]]) -> dict:
    """What the owner approved (resolved before they were asked), or resolved now if nobody needed to be asked."""
    r = a.get("resolved")
    return r if isinstance(r, dict) else (await resolve(s, a))["resolved"]


def _period(a: datetime, b: datetime) -> str:
    if b.date() == a.date():
        return f"{a:%a %Y-%m-%d %H:%M}–{b:%H:%M}"
    return f"{a:%a %Y-%m-%d %H:%M} – {b:%a %Y-%m-%d %H:%M}"


# --- Calendar: reading -----------------------------------------------------------------------------------------


def _attendees(ev: dict) -> list[dict]:
    return [x for x in ev.get("attendees") or [] if isinstance(x, dict)]


def _others(ev: dict) -> list[dict]:
    """Guests other than the owner and rooms: the people Google emails."""
    return [x for x in _attendees(ev) if not x.get("self") and not x.get("resource")]


def _me(ev: dict) -> dict | None:
    return next((x for x in _attendees(ev) if x.get("self")), None)


def _organizer_self(ev: dict) -> bool:
    org = ev.get("organizer")
    return not isinstance(org, dict) or bool(org.get("self"))


def _person(p: Any) -> str:
    if not isinstance(p, dict):
        return "?"
    name, mail = one_line(p.get("displayName"), 60), one_line(p.get("email"), 100)
    return f"{name} <{mail}>" if name and mail else name or mail or "?"


def _event_line(e: dict, tz: ZoneInfo) -> str:
    bits = [when_text(e.get("start"), e.get("end"), tz), "“" + one_line(e.get("summary") or "(no title)", 150) + "”"]
    if e.get("location"):
        bits.append("@ " + one_line(e["location"], 100))
    guests = _others(e)
    me = _me(e)
    if guests:
        bits.append(f"{len(guests)} guest(s)")
    if me and not _organizer_self(e):
        bits.append(f"invited by {_person(e.get('organizer'))}, you: {RSVP_WORDS.get(str(me.get('responseStatus')), '?')}")
    if e.get("status") == "tentative":
        bits.append("tentative")
    return f"- [{e.get('id')}] " + " · ".join(bits)


def _cal_words(cal: str) -> str:
    return "the main calendar" if cal == "primary" else f"calendar {cal}"


def _cal_of(a: dict) -> str:
    ref = a.get("event") or {}
    if ref.get("calendar") and a.get("calendar") and ref["calendar"] != a["calendar"]:
        raise ToolError("the event link names a different calendar than --calendar")
    return ref.get("calendar") or a.get("calendar") or "primary"


async def cal_calendars(s: Services, a: dict) -> Result:
    g = gg(s, "calendar")
    lines = [f"- {one_line(c.get('summaryOverride') or c.get('summary') or '?', 100)} [{c.get('id')}]"
             + (" · primary" if c.get("primary") else "") + f" · {one_line(c.get('accessRole'), 20)}"
             + (f" · {one_line(c.get('timeZone'), 40)}" if c.get("timeZone") else "")
             for c in await g.calendars()]
    if not lines:
        return "No calendars."
    return (f"The owner's calendars ({len(lines)}; use the id in [] with --calendar):\n"
            + untrusted("\n".join(lines), "calendar names from Google Calendar; shared calendars are named by others"))


async def cal_agenda(s: Services, a: dict) -> Result:
    g = gg(s, "calendar")
    cal = a.get("calendar") or "primary"
    start, end = span(a.get("start"), a.get("end"), g.tz, days=7)
    limit = min(a.get("limit", 50), 250)
    evs = await g.events(cal, start, end, limit=limit)
    head = f"{_cal_words(cal)}, {_period(start, end)} ({g.tz.key})"
    if not evs:
        return f"Nothing in {head}."
    more = f"\n(The first {limit}; ask for a shorter period or a higher -n for more.)" if len(evs) >= limit else ""
    return f"{len(evs)} event(s) in {head}:\n" + untrusted("\n".join(_event_line(e, g.tz) for e in evs), CAL_SOURCE) + more


async def cal_search(s: Services, a: dict) -> Result:
    g = gg(s, "calendar")
    (query,) = need(a, "query")
    cal = a.get("calendar") or "primary"
    start, end = span(a.get("start"), a.get("end"), g.tz, days=180, back=0 if a.get("start") else 180)
    limit = min(a.get("limit", 25), 100)
    evs = await g.events(cal, start, end, query=one_line(query, 300), limit=limit)
    head = f"{_cal_words(cal)}, {_period(start, end)}"
    if not evs:
        return f"No events match {one_line(query, 100)!r} in {head}."
    return f"{len(evs)} event(s) matching {one_line(query, 100)!r} in {head}:\n" + \
        untrusted("\n".join(_event_line(e, g.tz) for e in evs), CAL_SOURCE)


def _event_details(e: dict, tz: ZoneInfo) -> str:
    lines = [f"Title: {one_line(e.get('summary') or '(no title)', 300)}",
             f"When: {when_text(e.get('start'), e.get('end'), tz)} ({tz.key})"]
    if e.get("location"):
        lines.append(f"Where: {one_line(e['location'], 300)}")
    lines.append(f"Organizer: {'the owner' if _organizer_self(e) else _person(e.get('organizer'))}"
                 + f" · status: {one_line(e.get('status') or '?', 20)}")
    if e.get("recurrence"):
        lines.append("Repeats: " + one_line("; ".join(map(str, e["recurrence"])), 200))
    elif e.get("recurringEventId"):
        lines.append(f"One occurrence of a repeating event [{one_line(e['recurringEventId'], 300)}]")
    guests = _attendees(e)
    if guests:
        lines.append(f"Guests ({len(guests)}):")
        for x in guests[:100]:
            who = "the owner" if x.get("self") else _person(x)
            lines.append(f"  - {who}: {RSVP_WORDS.get(str(x.get('responseStatus')), '?')}"
                         + (" (organizer)" if x.get("organizer") else "") + (" (optional)" if x.get("optional") else ""))
    for ep in ((e.get("conferenceData") or {}).get("entryPoints") or [])[:3]:
        if isinstance(ep, dict) and str(ep.get("uri", "")).startswith("https://"):
            lines.append(f"Join ({one_line(ep.get('entryPointType'), 20)}): {one_line(ep['uri'], 300)}")
    if str(e.get("htmlLink", "")).startswith("https://www.google.com/calendar/"):
        lines.append(f"Open in Google Calendar: {one_line(e['htmlLink'], 500)}")
    if e.get("description"):
        lines += ["Description:", block(e["description"], 8000)]
    return "\n".join(lines)


async def cal_event(s: Services, a: dict) -> Result:
    g = gg(s, "calendar")
    (ref,) = need(a, "event")
    cal = _cal_of(a)
    e = await g.event(cal, ref["id"])
    return f"Event [{e.get('id') or ref['id']}] in {_cal_words(cal)}:\n" + untrusted(_event_details(e, g.tz), CAL_SOURCE)


async def cal_free(s: Services, a: dict) -> Result:
    g = gg(s, "calendar")
    need(a, "start", "end")
    cal = a.get("calendar") or "primary"
    start, end = span(a["start"], a["end"], g.tz)
    if end - start > timedelta(days=62):
        raise ToolError("at most 2 months at once")
    busy = []
    for b in await g.freebusy(cal, start, end):
        x, y = read_time({"dateTime": b.get("start")}, g.tz), read_time({"dateTime": b.get("end")}, g.tz)
        if isinstance(x, datetime) and isinstance(y, datetime):
            busy.append((max(x, start), min(y, end)))
    busy.sort()
    free, t = [], start
    for x, y in busy:
        if x > t:
            free.append((t, x))
        t = max(t, y)
    if t < end:
        free.append((t, end))
    free = [(x, y) for x, y in free if y - x >= timedelta(minutes=15)]
    out = [f"{_cal_words(cal).capitalize()}, {_period(start, end)} ({g.tz.key}):",
           "Busy: " + ("none" if not busy else ""), *(f"  - {_period(x, y)}" for x, y in busy[:200]),
           "Free (15 min or more): " + ("none" if not free else ""), *(f"  - {_period(x, y)}" for x, y in free[:200])]
    return "\n".join(out)


# --- Calendar: changing ------------------------------------------------------------------------------------------


async def _calendar_name(g: Google, cal: str) -> str:
    if cal == "primary":
        return "the owner's main calendar"
    c = await g.calendar(cal)
    return f"the calendar “{qt(c.get('summary') or cal, 80)}” [{cal}]"


async def _resolve_add(s: Services, a: dict) -> dict:
    g = gg(s, "calendar", write=True)
    title, start = need(a, "title", "start")
    title = clean_input(title)
    if not title:
        raise ToolError("the event needs a title")
    cal = a.get("calendar") or "primary"
    st, en = event_times(start, a.get("end"), g.tz)
    body: dict = {"summary": title, "start": st, "end": en}
    if a.get("location"):
        body["location"] = clean_input(a["location"])
    if a.get("description"):
        body["description"] = clean_input(a["description"])
    guests = list(a.get("attendees") or [])
    if guests:
        body["attendees"] = [{"email": e} for e in guests]
    return {"resolved": {"calendar": cal, "calendar_name": await _calendar_name(g, cal), "body": body,
                         "notify": bool(guests)}}


async def cal_add(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_add)
    g = gg(s, "calendar", write=True)
    ev = await g.insert_event(r["calendar"], r["body"], r["notify"])
    b = r["body"]
    n = len(b.get("attendees") or [])
    return (f"Added “{one_line(b['summary'], 150)}” ({when_text(b['start'], b['end'], g.tz)}) to {r['calendar_name']} "
            f"[{ev.get('id')}]" + (f"; invitations were emailed to {n} guest(s)." if n else "."))


async def describe_add(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    b, tz = r.get("body") or {}, _tz(s)
    lines = [f"Add the event “{qt(b.get('summary'), 150)}” to {r.get('calendar_name')}",
             f"  When: {when_text(b.get('start'), b.get('end'), tz)} ({tz.key})"]
    if b.get("location"):
        lines.append(f"  Where: “{qt(b['location'], 200)}”")
    guests = [str(x.get("email")) for x in b.get("attendees") or []]
    if guests:
        lines.append(f"  Guests ({len(guests)}), each gets an email invitation from the owner: "
                     + ", ".join(clean(x) for x in guests))
    if b.get("description"):
        lines += ["  Description:", clean_block(b["description"])]
    return "\n".join(lines)


async def _event_for_change(g: Google, a: dict) -> tuple[str, dict]:
    (ref,) = need(a, "event")
    cal = _cal_of(a)
    ev = await g.event(cal, ref["id"])
    if ev.get("status") == "cancelled":
        raise ToolError("that event is cancelled")
    if not isinstance(ev.get("etag"), str) or not isinstance(ev.get("id"), str):
        raise ToolError("Google Calendar sent that event in an unexpected form")
    return cal, ev


def _base(g: Google, cal: str, ev: dict, name: str) -> dict:
    return {"calendar": cal, "calendar_name": name, "event": ev["id"], "etag": ev["etag"],
            "title": one_line(ev.get("summary") or "(no title)", 150), "when": when_text(ev.get("start"), ev.get("end"), g.tz),
            "recurring": bool(ev.get("recurrence")), "organizer": _person(ev.get("organizer")),
            "organizer_self": _organizer_self(ev)}


def _new_times(ev: dict, start: str | None, end: str | None, tz: ZoneInfo) -> tuple[dict, dict]:
    """New start/end: both given; only the start (the event keeps its length); or only the end."""
    if start and end:
        return event_times(start, end, tz)
    old_a, old_b = read_time(ev.get("start"), tz), read_time(ev.get("end"), tz)
    if start:
        a = parse_when(start, tz)
        if old_a is not None and old_b is not None and isinstance(a, datetime) == isinstance(old_a, datetime):
            return event_time(a, tz), event_time(a + (old_b - old_a), tz)
        return event_times(start, None, tz)
    if old_a is None:
        raise ToolError("give the new start too")
    if isinstance(old_a, datetime):
        b = parse_when(end, tz, base=old_a.date())
        if not isinstance(b, datetime) or b <= old_a:
            raise ToolError("the event has times: the end must be a time after its start")
        return event_time(old_a, tz), event_time(b, tz)
    b = parse_when(end, tz, base=old_a)
    if isinstance(b, datetime) or b < old_a:
        raise ToolError("it's an all-day event: the end must be a date, not before its start")
    return event_time(old_a, tz), event_time(b + timedelta(days=1), tz)


async def _resolve_change(s: Services, a: dict) -> dict:
    g = gg(s, "calendar", write=True)
    cal, ev = await _event_for_change(g, a)
    patch: dict = {}
    changes: list[list[str]] = []
    if a.get("title") is not None:
        new = clean_input(a["title"])
        if not new:
            raise ToolError("the title can't be empty")
        if new != (ev.get("summary") or ""):
            patch["summary"] = new
            changes.append(["title", one_line(ev.get("summary"), 150), new])
    if a.get("start") or a.get("end"):
        st, en = _new_times(ev, a.get("start"), a.get("end"), g.tz)
        patch["start"], patch["end"] = st, en
        changes.append(["when", when_text(ev.get("start"), ev.get("end"), g.tz), when_text(st, en, g.tz)])
    for key in ("location", "description"):
        if a.get(key) is not None:
            new = clean_input(a[key])
            if new != (ev.get(key) or ""):
                patch[key] = new
                changes.append([key, one_line(ev.get(key), 150) if key == "location" else "", new])
    added: list[str] = []
    if a.get("attendees") is not None:
        old = _attendees(ev)
        by_mail = {str(x.get("email", "")).lower(): x for x in old}
        wanted = list(a["attendees"])
        keep = [x for x in old if x.get("self") or x.get("resource")]  # the owner and rooms stay
        new_list = keep + [by_mail.get(e, {"email": e}) for e in wanted if by_mail.get(e) not in keep]
        added = [e for e in wanted if e not in by_mail]
        removed = [m for m, x in by_mail.items() if m not in wanted and not x.get("self") and not x.get("resource")]
        if added or removed:
            patch["attendees"] = new_list
            changes.append(["guests", ", ".join(removed), ", ".join(added)])
    if not patch:
        raise ToolError("nothing to change (give a new title, start/end, location, description or guests)")
    guests = len([x for x in patch.get("attendees", ev.get("attendees") or []) if isinstance(x, dict)
                  and not x.get("self") and not x.get("resource")])
    r = _base(g, cal, ev, await _calendar_name(g, cal))
    r.update(patch=patch, changes=changes, notify=bool(_others(ev)) or bool(added), guests=guests)
    return {"resolved": r}


async def cal_change(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_change)
    g = gg(s, "calendar", write=True)
    await g.patch_event(r["calendar"], r["event"], r["patch"], r["etag"], r["notify"])
    return f"Changed “{r['title']}” [{r['event']}]" + ("; the guests were told by email." if r["notify"] else ".")


def _repeating(r: dict) -> str:
    return " (a REPEATING event: every occurrence)" if r.get("recurring") else ""


async def describe_change(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    lines = [f"Change the event “{qt(r.get('title'), 150)}” ({clean(r.get('when'))}) in {r.get('calendar_name')}"
             + _repeating(r) + ":"]
    for key, old, new in r.get("changes") or []:
        if key == "description":
            lines += ["  description →", clean_block(new)]
        elif key == "guests":
            lines.append("  guests: " + "; ".join(x for x in (f"add {clean(new)}" if new else "",
                                                               f"remove {clean(old)}" if old else "") if x))
        else:
            lines.append(f"  {key}: “{qt(old, 150)}” → “{qt(new, 150)}”")
    if r.get("notify"):
        lines.append(f"  The guests are told by email ({r.get('guests', '?')} after the change).")
    if not r.get("organizer_self"):
        lines.append(f"  (The organizer is {clean(r.get('organizer'), 100)}; the owner is a guest.)")
    return "\n".join(lines)


async def _resolve_cancel(s: Services, a: dict) -> dict:
    g = gg(s, "calendar", write=True)
    cal, ev = await _event_for_change(g, a)
    r = _base(g, cal, ev, await _calendar_name(g, cal))
    r.update(guests=len(_others(ev)), notify=_organizer_self(ev) and bool(_others(ev)))
    return {"resolved": r}


async def cal_cancel(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_cancel)
    g = gg(s, "calendar", write=True)
    await g.delete_event(r["calendar"], r["event"], r["etag"], r["notify"])
    if not r["organizer_self"]:
        return f"Removed “{r['title']}” from the owner's calendar."
    return f"Deleted “{r['title']}” [{r['event']}]" + ("; the guests got a cancellation email." if r["notify"] else ".")


async def describe_cancel(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    head = f"“{qt(r.get('title'), 150)}” ({clean(r.get('when'))})"
    if not r.get("organizer_self"):
        return (f"Remove the event {head} from {r.get('calendar_name')}{_repeating(r)}; the owner is a guest, the organizer "
                f"{clean(r.get('organizer'), 100)} keeps it")
    line = f"Delete the event {head} from {r.get('calendar_name')}{_repeating(r)}"
    if r.get("notify"):
        line += f"; its {r.get('guests')} guest(s) get a cancellation email"
    return line + "\n  (Google keeps it in the calendar's trash for 30 days.)"


async def _resolve_respond(s: Services, a: dict) -> dict:
    g = gg(s, "calendar", write=True)
    (answer,) = need(a, "response")
    cal, ev = await _event_for_change(g, a)
    me = _me(ev)
    if me is None or _organizer_self(ev):
        raise ToolError("the owner isn't invited to that event (it's their own, or they aren't on its guest list)")
    attendees = [dict(x, responseStatus=RSVP[answer]) if x.get("self") else x for x in _attendees(ev)]
    r = _base(g, cal, ev, await _calendar_name(g, cal))
    r.update(answer=answer, before=str(me.get("responseStatus") or "needsAction"), patch={"attendees": attendees},
             notify=True)
    return {"resolved": r}


async def cal_respond(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_respond)
    g = gg(s, "calendar", write=True)
    await g.patch_event(r["calendar"], r["event"], r["patch"], r["etag"], True)
    return f"Answered “{r['answer']}” to “{r['title']}”; the organizer was told."


async def describe_respond(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    word = RSVP_WORDS.get(RSVP.get(str(r.get("answer")), ""), "?")
    return (f"Answer “{clean(r.get('answer'))}” ({word}) to the invitation “{qt(r.get('title'), 150)}” "
            f"({clean(r.get('when'))}){_repeating(r)} from {clean(r.get('organizer'), 100)}; the organizer is told by email"
            f"\n  (now: {RSVP_WORDS.get(str(r.get('before')), '?')})")


# --- Contacts ----------------------------------------------------------------------------------------------------


def _pid(p: dict) -> str:
    return str(p.get("resourceName") or "").removeprefix("people/")


def _values(p: dict, key: str, field: str = "value", n: int = 10) -> list[str]:
    return [one_line(x.get(field), 120) for x in p.get(key) or [] if isinstance(x, dict) and x.get(field)][:n]


def _name(p: dict) -> str:
    return (_values(p, "names", "displayName", 1) or _values(p, "names", "unstructuredName", 1) or ["(no name)"])[0]


def _contact_line(p: dict) -> str:
    bits = [_name(p)]
    for key in ("emailAddresses", "phoneNumbers"):
        if _values(p, key):
            bits.append(", ".join(_values(p, key, n=3)))
    org = _values(p, "organizations", "name", 1)
    if org:
        bits.append(org[0])
    return f"- [{_pid(p)}] " + " · ".join(bits)


CONTACT_SOURCE = "from Google Contacts; names and notes can come from other people's profiles"


async def contacts_search(s: Services, a: dict) -> Result:
    g = gg(s, "contacts")
    (query,) = need(a, "query")
    people = await g.search_contacts(one_line(query, 300), min(a.get("limit", 20), 30))
    if not people:
        return f"No contacts match {one_line(query, 100)!r}."
    return f"{len(people)} contact(s):\n" + untrusted("\n".join(_contact_line(p) for p in people), CONTACT_SOURCE)


async def contacts_show(s: Services, a: dict) -> Result:
    g = gg(s, "contacts")
    (rid,) = need(a, "contact")
    p = await g.person(rid)
    lines = [f"Name: {_name(p)}"]
    for key, label, field in (("emailAddresses", "Email", "value"), ("phoneNumbers", "Phone", "value"),
                              ("organizations", "Organization", "name"), ("addresses", "Address", "formattedValue"),
                              ("urls", "Web", "value")):
        for v in _values(p, key, field):
            lines.append(f"{label}: {v}")
    for b in p.get("birthdays") or []:
        d = (b or {}).get("date") if isinstance(b, dict) else None
        if isinstance(d, dict):
            lines.append("Birthday: " + "-".join(str(d[k]) for k in ("year", "month", "day") if d.get(k)))
            break
    notes = [x.get("value") for x in p.get("biographies") or [] if isinstance(x, dict) and x.get("value")]
    if notes:
        lines += ["Notes:", block("\n".join(map(str, notes)), 5000)]
    return f"Contact [{_pid(p) or rid.removeprefix('people/')}]:\n" + untrusted("\n".join(lines), CONTACT_SOURCE)


def _contact_body(a: dict) -> tuple[dict, list[str]]:
    body: dict = {}
    fields = []
    if a.get("name") is not None:
        name = clean_input(a["name"])
        if not name:
            raise ToolError("the name can't be empty")
        body["names"] = [{"unstructuredName": name}]
        fields.append("names")
    if a.get("emails") is not None:
        body["emailAddresses"] = [{"value": e} for e in a["emails"]]
        fields.append("emailAddresses")
    if a.get("phones") is not None:
        body["phoneNumbers"] = [{"value": p} for p in a["phones"]]
        fields.append("phoneNumbers")
    if a.get("notes") is not None:
        body["biographies"] = [{"value": clean_input(a["notes"]), "contentType": "TEXT_PLAIN"}] if a["notes"].strip() else []
        fields.append("biographies")
    return body, fields


async def _resolve_contact_add(s: Services, a: dict) -> dict:
    gg(s, "contacts", write=True)
    need(a, "name")
    body, _ = _contact_body(a)
    return {"resolved": {"body": body}}


async def contacts_add(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_contact_add)
    p = await gg(s, "contacts", write=True).create_contact(r["body"])
    return f"Added the contact {one_line(r['body']['names'][0]['unstructuredName'], 100)} [{_pid(p)}]."


def _shown(body: dict) -> list[str]:
    out = []
    for key, label in (("emailAddresses", "emails"), ("phoneNumbers", "phones")):
        if key in body:
            out.append(f"  {label}: " + (", ".join(clean(x["value"], 120) for x in body[key]) or "(none)"))
    return out


async def describe_contact_add(s: Services, a: dict) -> str:
    b = (a.get("resolved") or {}).get("body") or {}
    lines = [f"Add the contact “{qt(b.get('names', [{}])[0].get('unstructuredName'), 120)}” to the owner's Google Contacts",
             *_shown(b)]
    notes = (b.get("biographies") or [{}])[0].get("value") if b.get("biographies") else ""
    if notes:
        lines += ["  notes:", clean_block(notes)]
    return "\n".join(lines)


async def _resolve_contact_change(s: Services, a: dict) -> dict:
    g = gg(s, "contacts", write=True)
    (rid,) = need(a, "contact")
    body, fields = _contact_body(a)
    if not fields:
        raise ToolError("nothing to change (give a name, emails, phones or notes)")
    p = await g.person(rid)
    if not isinstance(p.get("etag"), str):
        raise ToolError("Google Contacts sent that contact in an unexpected form")
    changes = []
    for key, label, field in (("names", "name", "unstructuredName"), ("emailAddresses", "emails", "value"),
                              ("phoneNumbers", "phones", "value"), ("biographies", "notes", "value")):
        if key in body:
            old = _name(p) if key == "names" else ", ".join(_values(p, key)) if key != "biographies" else \
                block("\n".join(_values(p, key)), 2000)
            new = ", ".join(str(x.get(field)) for x in body[key])
            changes.append([label, old, new])
    body.update(etag=p["etag"], resourceName=rid)
    return {"resolved": {"contact": rid, "name": _name(p), "body": body, "fields": fields, "changes": changes}}


async def contacts_change(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_contact_change)
    await gg(s, "contacts", write=True).update_contact(r["contact"], r["body"], r["fields"])
    return f"Changed the contact {one_line(r['name'], 100)} [{r['contact'].removeprefix('people/')}]."


async def describe_contact_change(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    lines = [f"Change the contact “{qt(r.get('name'), 120)}” [{clean(str(r.get('contact', '')).removeprefix('people/'))}]:"]
    for label, old, new in r.get("changes") or []:
        if label == "notes":
            lines += ["  notes →", clean_block(new or "(none)")]
        else:
            lines.append(f"  {label}: “{qt(old or '(none)', 200)}” → “{qt(new or '(none)', 200)}”")
    return "\n".join(lines)


# --- Drive -------------------------------------------------------------------------------------------------------

KINDS = {"application/vnd.google-apps.document": "Google Doc", "application/vnd.google-apps.spreadsheet": "Google Sheet",
         "application/vnd.google-apps.presentation": "Google Slides", "application/vnd.google-apps.folder": "folder",
         "application/vnd.google-apps.form": "Google Form", "application/pdf": "PDF"}
EXPORT = {"application/vnd.google-apps.document": "text/plain", "application/vnd.google-apps.spreadsheet": "text/csv",
          "application/vnd.google-apps.presentation": "text/plain"}
TEXT_TYPES = {"application/json", "application/xml", "application/x-yaml", "application/yaml", "application/csv",
              "application/javascript", "application/x-sh", "application/sql", "application/x-subrip"}
DRIVE_SOURCE = "from Google Drive; file names and contents can be written by anyone who shares or edits them"


def _kind(f: dict) -> str:
    mime = str(f.get("mimeType") or "")
    return KINDS.get(mime) or one_line(mime, 60) or "file"


def _file_line(f: dict) -> str:
    bits = [one_line(f.get("name") or "(no name)", 150), _kind(f)]
    if f.get("size"):
        bits.append(size_text(f["size"]))
    if f.get("modifiedTime"):
        bits.append("modified " + str(f["modifiedTime"])[:10])
    owners = [one_line((o or {}).get("displayName"), 40) for o in f.get("owners") or [] if isinstance(o, dict)]
    if owners:
        bits.append("owner " + ", ".join(owners[:2]))
    if f.get("shared"):
        bits.append("shared")
    return f"- [{f.get('id')}] " + " · ".join(bits)


async def drive_search(s: Services, a: dict) -> Result:
    g = gg(s, "drive")
    (query,) = need(a, "query")
    files = await g.files(drive_search_query(query), min(a.get("limit", 20), 50))
    if not files:
        return f"No Drive files match {one_line(query, 100)!r}."
    return f"{len(files)} file(s):\n" + untrusted("\n".join(_file_line(f) for f in files), DRIVE_SOURCE)


async def drive_list(s: Services, a: dict) -> Result:
    g = gg(s, "drive")
    folder = a.get("folder") or "root"
    files = await g.files(drive_folder_query(folder), min(a.get("limit", 50), 100), order="folder,modifiedTime desc")
    where = "My Drive" if folder == "root" else f"folder {folder}"
    if not files:
        return f"Nothing in {where}."
    return f"{len(files)} item(s) in {where}:\n" + untrusted("\n".join(_file_line(f) for f in files), DRIVE_SOURCE)


async def drive_info(s: Services, a: dict) -> Result:
    g = gg(s, "drive")
    (fid,) = need(a, "file")
    f = await g.file(fid)
    lines = [f"Name: {one_line(f.get('name'), 300)}", f"Type: {_kind(f)}"]
    for key, label in (("size", "Size"), ("createdTime", "Created"), ("modifiedTime", "Modified")):
        if f.get(key):
            lines.append(f"{label}: " + (size_text(f[key]) if key == "size" else str(f[key])[:16].replace("T", " ")))
    owners = [one_line((o or {}).get("displayName"), 60) for o in f.get("owners") or [] if isinstance(o, dict)]
    if owners:
        lines.append("Owner: " + ", ".join(owners))
    if isinstance(f.get("lastModifyingUser"), dict):
        lines.append("Last changed by: " + one_line(f["lastModifyingUser"].get("displayName"), 60))
    lines.append("Shared: " + ("yes" if f.get("shared") else "no"))
    if str(f.get("webViewLink", "")).startswith("https://"):
        lines.append(f"Open: {one_line(f['webViewLink'], 500)}")
    if f.get("description"):
        lines += ["Description:", block(f["description"], 3000)]
    return f"Drive file [{fid}]:\n" + untrusted("\n".join(lines), DRIVE_SOURCE)


async def drive_read(s: Services, a: dict) -> Result:
    g = gg(s, "drive")
    (fid,) = need(a, "file")
    f = await g.file(fid)
    mime = str(f.get("mimeType") or "")
    if mime in EXPORT:
        data, cut = await g.export(fid, EXPORT[mime])
    elif mime.startswith("text/") or mime in TEXT_TYPES:
        data, cut = await g.media(fid)
    else:
        raise ToolError(f"that file is {_kind(f)}: only Google Docs, Sheets, Slides and plain-text files can be read "
                        "(no PDFs, images, Office or other binary files); the owner can open it in Drive")
    if b"\x00" in data[:65536]:
        raise ToolError("that file isn't text (binary content); it can't be read here")
    text = block(data.decode("utf-8", errors="replace").lstrip("﻿"), MAX_TEXT)
    note = f"\n[cut: only the first {MAX_TEXT // 1000} KB]" if cut else ""
    what = _kind(f) + (" (first tab, as CSV)" if mime.endswith("spreadsheet") else "")
    return (f"Drive file [{fid}] ({what}):\n"
            + untrusted(f"Name: {one_line(f.get('name'), 300)}\n\n{text}{note}", DRIVE_SOURCE))


# --- Sheets ------------------------------------------------------------------------------------------------------

SHEET_SOURCE = "from Google Sheets; whoever can edit the spreadsheet wrote this"


def _tabs(meta: dict) -> list[dict]:
    return [sh.get("properties") or {} for sh in meta.get("sheets") or [] if isinstance(sh, dict)]


def _row_text(row: list, width: int = 0) -> str:
    cells = [one_line(c, width) if width else one_line(c, 5000) for c in row]
    return " | ".join(cells)


async def sheets_read(s: Services, a: dict) -> Result:
    g = gg(s, "sheets")
    (sid,) = need(a, "spreadsheet")
    meta = await g.spreadsheet(sid)
    tabs = _tabs(meta)
    rng = a.get("range") or (quote_tab(str(tabs[0].get("title"))) if tabs else "A1:Z1000")
    data = await g.values(sid, rng)
    rows = [r for r in data.get("values") or [] if isinstance(r, list)]
    limit = min(a.get("limit", 200), 1000)
    start = first_row(data.get("range"))
    lines, size = [], 0
    for n, row in enumerate(rows[:limit]):
        line = f"{start + n}: {_row_text(row)}"
        size += len(line)
        if size > MAX_TEXT:
            lines.append(f"[cut at {MAX_TEXT // 1000} KB]")
            break
        lines.append(line)
    tab_list = ", ".join(f"{one_line(t.get('title'), 60)} ({(t.get('gridProperties') or {}).get('rowCount', '?')} rows)"
                         for t in tabs[:50])
    more = f"\n(The first {limit} of {len(rows)} rows; use a range or -n for more.)" if len(rows) > limit else ""
    body = f"Title: {one_line((meta.get('properties') or {}).get('title'), 200)}\nTabs: {tab_list}\n\n" + \
        ("\n".join(lines) or "(empty)")
    return (f"Spreadsheet [{sid}], {one_line(data.get('range') or rng, 120)}: {len(rows)} row(s), shown as "
            f"\"ROW: cell | cell\":\n" + untrusted(body, SHEET_SOURCE) + more)


async def _resolve_rows(s: Services, a: dict, overwrite: bool) -> dict:
    g = gg(s, "sheets", write=True)
    sid, rng, rows = need(a, "spreadsheet", "range", "rows")
    meta = await g.spreadsheet(sid)
    titles = [str(t.get("title") or "") for t in _tabs(meta)]
    if not titles:
        raise ToolError("that spreadsheet has no tabs")
    tab = range_tab(rng)
    if tab is None:
        tab, cells = titles[0], rng
    else:
        match = [t for t in titles if t == tab] or [t for t in titles if t.casefold() == tab.casefold()]
        if not match:
            raise ToolError(f"the spreadsheet has no tab “{qt(tab, 60)}” (its tabs: "
                            + ", ".join(qt(t, 40) for t in titles[:20]) + ")")
        tab, cells = match[0], (rng.rsplit("!", 1)[1] if "!" in rng else "")
    ncols = max(len(r) for r in rows)
    if overwrite:
        cells = target_area(cells, len(rows), ncols)
    full = quote_tab(tab) + (f"!{cells}" if cells else "")
    r = {"spreadsheet": sid, "title": one_line((meta.get("properties") or {}).get("title") or "?", 150), "tab": tab,
         "range": full, "rows": rows, "cols": ncols}
    if overwrite:
        r["before"] = [x for x in (await g.values(sid, full)).get("values") or [] if isinstance(x, list)]
    return {"resolved": r}


async def _resolve_append(s: Services, a: dict) -> dict:
    return await _resolve_rows(s, a, False)


async def _resolve_update(s: Services, a: dict) -> dict:
    return await _resolve_rows(s, a, True)


async def sheets_append(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_append)
    out = await gg(s, "sheets", write=True).append_rows(r["spreadsheet"], r["range"], r["rows"])
    where = one_line((out.get("updates") or {}).get("updatedRange") or r["range"], 120)
    return f"Added {len(r['rows'])} row(s) to “{r['title']}” ({where})."


async def sheets_update(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_update)
    g = gg(s, "sheets", write=True)
    now = [x for x in (await g.values(r["spreadsheet"], r["range"])).get("values") or [] if isinstance(x, list)]
    if now != r.get("before", now):
        raise ToolError("those cells: " + CHANGED)
    out = await g.update_rows(r["spreadsheet"], r["range"], r["rows"])
    return f"Wrote {out.get('updatedCells', '?')} cell(s) in “{r['title']}” ({one_line(out.get('updatedRange') or r['range'], 120)})."


def _preview(rows: list, start: int | None, n: int = 5) -> list[str]:
    lines = [f"    {f'{start + i}: ' if start else f'{i + 1}. '}{clean(_row_text(row, 40), 200)}" for i, row in enumerate(rows[:n])]
    if len(rows) > n:
        lines.append(f"    … and {len(rows) - n} more row(s)")
    return lines


async def describe_append(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    rows = r.get("rows") or []
    return "\n".join([f"Add {len(rows)} row(s) × {r.get('cols')} column(s) to the spreadsheet “{qt(r.get('title'), 120)}”, "
                      f"tab “{qt(r.get('tab'), 60)}” [{clean(r.get('spreadsheet'))}], below the table in "
                      f"{clean(r.get('range'), 120)}:", *_preview(rows, None)])


async def describe_update(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    rows, start = r.get("rows") or [], first_row(r.get("range"))
    before = r.get("before") or []
    lines = [f"Overwrite {clean(r.get('range'), 120)} ({len(rows)} row(s) × {r.get('cols')} column(s)) in the spreadsheet "
             f"“{qt(r.get('title'), 120)}” [{clean(r.get('spreadsheet'))}]:", "  now:"]
    lines += _preview(before, start) if any(any(str(c) for c in row) for row in before) else ["    (empty)"]
    lines += ["  new:", *_preview(rows, start)]
    return "\n".join(lines)


async def sheets_create(s: Services, a: dict) -> Result:
    g = gg(s, "sheets", write=True)
    (title,) = need(a, "title")
    out = await g.create_spreadsheet(clean_input(title))
    sid = str(out.get("spreadsheetId") or "")
    if not FILE_ID_RE.fullmatch(sid):
        raise ToolError("Google Sheets didn't say which spreadsheet it made")
    return (f"Created the spreadsheet “{one_line(title, 150)}” [{sid}]: https://docs.google.com/spreadsheets/d/{sid}/edit "
            "(only the owner can see it until they share it).")


# --- Docs --------------------------------------------------------------------------------------------------------

DOC_SOURCE = "from Google Docs; whoever can edit the document wrote this"


async def docs_read(s: Services, a: dict) -> Result:
    g = gg(s, "docs")
    (did,) = need(a, "doc")
    d = await g.document(did)
    text = block(doc_text(d), MAX_TEXT)
    return f"Google Doc [{did}]:\n" + untrusted(f"Title: {one_line(d.get('title'), 300)}\n\n{text or '(empty)'}", DOC_SOURCE)


async def docs_create(s: Services, a: dict) -> Result:
    g = gg(s, "docs", write=True)
    (title,) = need(a, "title")
    out = await g.create_document(clean_input(title))
    did = str(out.get("documentId") or "")
    if not FILE_ID_RE.fullmatch(did):
        raise ToolError("Google Docs didn't say which document it made")
    text = clean_input(a.get("text") or "")
    if text:
        await g.doc_update(did, [{"insertText": {"location": {"index": 1}, "text": text}}])
    return (f"Created the Google Doc “{one_line(title, 150)}” [{did}]: https://docs.google.com/document/d/{did}/edit "
            "(only the owner can see it until they share it).")


async def _resolve_doc_append(s: Services, a: dict) -> dict:
    g = gg(s, "docs", write=True)
    did, text = need(a, "doc", "text")
    text = clean_input(text)
    if not text:
        raise ToolError("nothing to add")
    d = await g.document(did, fields="documentId,title")
    return {"resolved": {"doc": did, "title": one_line(d.get("title") or "(untitled)", 150), "text": text}}


async def docs_append(s: Services, a: dict) -> Result:
    r = await _resolved(s, a, _resolve_doc_append)
    await gg(s, "docs", write=True).doc_update(r["doc"], [{"insertText": {"endOfSegmentLocation": {}, "text": "\n" + r["text"]}}])
    return f"Added {len(r['text'])} characters to the end of “{r['title']}”."


async def describe_doc_append(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    text = str(r.get("text") or "")
    return (f"Add {len(text)} characters at the end of the Google Doc “{qt(r.get('title'), 150)}” [{clean(r.get('doc'))}]:\n"
            + clean_block(text))


GOOGLE_OPS = [
    # Calendar: reading never asks; a new event without guests doesn't either. Invitations, changes, cancelling and
    # answering email other people (or change what's there): they ask.
    Op("calendar.calendars", False, cal_calendars), Op("calendar.agenda", False, cal_agenda),
    Op("calendar.search", False, cal_search), Op("calendar.event", False, cal_event), Op("calendar.free", False, cal_free),
    Op("calendar.add", False, cal_add, describe_add, "Add event"),
    Op("calendar.change", True, cal_change, describe_change, "Change event"),
    Op("calendar.cancel", True, cal_cancel, describe_cancel, "CANCEL event"),
    Op("calendar.respond", True, cal_respond, describe_respond, "Answer invitation"),
    Op("contacts.search", False, contacts_search), Op("contacts.show", False, contacts_show),
    Op("contacts.add", True, contacts_add, describe_contact_add, "Add contact"),
    Op("contacts.change", True, contacts_change, describe_contact_change, "Change contact"),
    # Drive: read only (the login has no scope to move, share or delete).
    Op("drive.search", False, drive_search), Op("drive.list", False, drive_list), Op("drive.info", False, drive_info),
    Op("drive.read", False, drive_read),
    Op("sheets.read", False, sheets_read), Op("sheets.create", False, sheets_create),
    Op("sheets.append", True, sheets_append, describe_append, "Add rows"),
    Op("sheets.update", True, sheets_update, describe_update, "OVERWRITE cells"),
    Op("docs.read", False, docs_read), Op("docs.create", False, docs_create),
    Op("docs.append", True, docs_append, describe_doc_append, "Append to doc"),
]
OPS.update({op.name: op for op in GOOGLE_OPS})
PRE_RESOLVE.update({
    "calendar.add": _resolve_add, "calendar.change": _resolve_change, "calendar.cancel": _resolve_cancel,
    "calendar.respond": _resolve_respond, "contacts.add": _resolve_contact_add, "contacts.change": _resolve_contact_change,
    "sheets.append": _resolve_append, "sheets.update": _resolve_update, "docs.append": _resolve_doc_append,
})


def _emails_people(a: dict) -> bool:
    """Whether Google emails other people for this (unknown counts as yes): such a request always asks the owner."""
    r = a.get("resolved")
    return not isinstance(r, dict) or bool(r.get("notify"))


for _name_ in ("calendar.add", "calendar.change", "calendar.cancel", "calendar.respond"):
    REACHES_OTHERS[_name_] = _emails_people
