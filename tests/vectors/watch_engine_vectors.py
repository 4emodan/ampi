"""Stage 2e-A1 vectors: the pure parts of the watcher engine, for the Rust port (2e-B1) to be checked against.

Groups E1-E3 of docs/rust/stage2-bridge.md section 9. Python is the oracle: `gen_watch_engine_vectors.py` (Python 3.12.3
only) runs every case through today's code and writes `watch_*.json`; `test_watch_engine_vectors.py` re-runs every stored
case on whatever Python runs the tests and fails on a difference or a stale file.

Files (all under tests/vectors/):

    watch_triggers.json   _fresh, _filter_lines, describe_item, and the module constants
    watch_time.json       _every and _at (DST of six zones, leap day, midnight, LATE_LIMIT, days filters, zone())
    watch_poll.json       poll() of every trigger kind with scripted ask / ask_tg / browse answers
    watch_pipeline.json   _clip, untrusted, _json_from_text, json_schema_for, _unlink, _defang, the system prompts
    watch_failure.json    WatchEngine._failure, _kept_error, TRANSIENT, REFUSED

Case format: {"id", "why", "input", "output"} or {"id", "why", "input", "error", "error_type"} when the function raises
(`error` is str(exception), exact on Python 3.12). Floats nan/inf in an output are written {"$float": "nan"|"inf"|"-inf"}.
Short forms inside an input (expanded before the call, so the files stay small):

    {"$ids": [prefix, n]}    -> ["<prefix>0", ..., "<prefix>n-1"]
    {"$fill": [text, n]}     -> text repeated n times

Time: nothing reads the real clock. `now` / `clock` is an ISO string with an offset; `tz` is an IANA name (needs tzdata).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

import ampi_tools.ops  # noqa: F401  (import order: avoids a circular import)
from ampi_tools import watch_spec as ws
from assistant_bridge.config import zone
from assistant_bridge.services import ServiceError
from assistant_bridge.watch import engine as eng
from assistant_bridge.watch import pipeline as pl
from assistant_bridge.watch import triggers as trig
from vectorlib import HERE, PYTHON

GENERATOR = "tests/vectors/gen_watch_engine_vectors.py"
UTC = timezone.utc


# ------------------------------------------------------------------------------------------------------ plumbing

def expand(v: Any) -> Any:
    if isinstance(v, dict):
        if set(v) == {"$ids"}:
            prefix, n = v["$ids"]
            return [f"{prefix}{i}" for i in range(n)]
        if set(v) == {"$fill"}:
            text, n = v["$fill"]
            return text * n
        if set(v) == {"$float"}:
            return float(v["$float"])
        return {k: expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [expand(x) for x in v]
    return v


def tag(v: Any) -> Any:
    """nan / inf are not JSON: tagged. Tuples become lists."""
    if isinstance(v, float):
        if math.isnan(v):
            return {"$float": "nan"}
        if math.isinf(v):
            return {"$float": "inf" if v > 0 else "-inf"}
        return v
    if isinstance(v, dict):
        return {k: tag(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [tag(x) for x in v]
    return v


def jsonable(v: Any) -> Any:
    return json.loads(json.dumps(tag(v), ensure_ascii=True))


class Cases:
    """A list of cases of one file; ids are `<prefix>-<n>`."""

    def __init__(self, prefix: str):
        self.prefix, self.items = prefix, []

    def add(self, why: str, inp: Any, sub: str = "") -> None:
        self.items.append({"id": f"{self.prefix}{'-' + sub if sub else ''}-{len(self.items):03d}", "why": why,
                           "input": jsonable(inp)})


class Family:
    def __init__(self, name: str, function: str, source: str, note: str, cases: Callable[[], list[dict]],
                 run: Callable[[Any], Any]):
        self.name, self.function, self.source, self.note, self.cases, self.run = name, function, source, note, cases, run


def compute(run: Callable[[Any], Any], inp: Any) -> dict:
    """The output (or the exact error) of one case, from today's code."""
    try:
        return {"output": jsonable(run(expand(inp)))}
    except Exception as e:  # noqa: BLE001 - a port must know which inputs crash Python too
        return {"error": str(e), "error_type": type(e).__name__}


def doc_of(fam: Family) -> dict:
    cases = []
    for c in fam.cases():
        cases.append({**c, **compute(fam.run, c["input"])})
    return {"python": PYTHON, "generator": GENERATOR, "function": fam.function, "source": fam.source, "note": fam.note,
            "cases": cases}


def dumps_doc(doc: dict) -> str:
    head = {k: v for k, v in doc.items() if k != "cases"}
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=True)}" for k, v in head.items()]
    cases = ",\n".join("  " + json.dumps(c, ensure_ascii=True) for c in doc["cases"])
    return "{\n" + ",\n".join(lines) + ',\n "cases": [\n' + cases + "\n ]\n}\n"


FAMILIES: list[Family] = []


# ================================================================================================ watch_triggers.json

def constants_out() -> dict:
    return {
        "triggers": {"SEEN_MAX": trig.SEEN_MAX, "MAX_ITEMS": trig.MAX_ITEMS, "GMAIL_PER_POLL": trig.GMAIL_PER_POLL,
                     "REGEX_TIMEOUT": trig.REGEX_TIMEOUT, "LATE_LIMIT_SECONDS": trig.LATE_LIMIT.total_seconds(),
                     "WEB_TEXT_MAX": trig.WEB_TEXT_MAX},
        "pipeline": {"IO_MAX": pl.IO_MAX, "SANDBOX_SOCKET": pl.SANDBOX_SOCKET, "APPROVAL_TTL": pl.APPROVAL_TTL,
                     "DOT_PATTERN": pl._DOT.pattern, "DOT_FLAGS": int(pl._DOT.flags)},
        "engine": {"TRANSIENT_PATTERN": eng.TRANSIENT.pattern, "TRANSIENT_FLAGS": int(eng.TRANSIENT.flags),
                   "REFUSED_PATTERN": eng.REFUSED.pattern, "REFUSED_FLAGS": int(eng.REFUSED.flags),
                   "RETRY_DELAYS": list(eng.RETRY_DELAYS), "FAILS_BEFORE_FAILING": eng.FAILS_BEFORE_FAILING,
                   "TRIGGER_FAILS_BEFORE_NOTICE": eng.TRIGGER_FAILS_BEFORE_NOTICE, "SOCIAL_FAILS": eng.SOCIAL_FAILS,
                   "SYNC_EVERY": eng.SYNC_EVERY, "PARKED_EVERY": eng.PARKED_EVERY, "RUNS_KEEP_DAYS": eng.RUNS_KEEP_DAYS,
                   "BUILDS_PER_DAY": eng.BUILDS_PER_DAY, "TESTS_PER_DAY": eng.TESTS_PER_DAY},
        "days": list(ws.DAYS),
    }


def run_triggers(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "constants":
        return constants_out()
    if fn == "_fresh":
        new, mem = trig._fresh(inp["ids"], inp.get("state"), *( [inp["cap"]] if "cap" in inp else []))
        if inp.get("digest"):  # big lists: only the shape and a hash of the memory
            seen = mem["seen"]
            mem = {**{k: v for k, v in mem.items() if k != "seen"},
                   "seen": {"len": len(seen), "head": seen[:3], "tail": seen[-3:],
                            "sha256": hashlib.sha256("\n".join(seen).encode()).hexdigest()}}
            new = {"len": len(new), "head": new[:3], "tail": new[-3:]}
        return [new, mem]
    if fn == "_filter_lines":
        return trig._filter_lines(inp["text"], inp["ignore"])
    if fn == "describe_item":
        return trig.describe_item(inp["item"])
    raise ValueError(fn)


def triggers_cases() -> list[dict]:
    c = Cases("trig")
    c.add("module constants of triggers.py, pipeline.py and engine.py that the port must share", {"fn": "constants"})

    # --- _fresh
    f = lambda why, **kw: c.add(why, {"fn": "_fresh", **kw}, "fresh")  # noqa: E731
    f("first poll: baseline of everything, nothing new", ids=["a", "b", "c"], state=None)
    f("first poll of nothing", ids=[], state=None)
    f("first poll keeps duplicates in the baseline (no dedupe on the baseline)", ids=["a", "a", "b"], state=None)
    f("first poll: baseline cut at SEEN_MAX", ids={"$ids": ["m", 2500]}, state=None, digest=True)
    f("empty state dict is not a baseline: everything is new", ids=["a", "b"], state={})
    f("nothing new", ids=["a", "b"], state={"seen": ["a", "b"]})
    f("one new id goes to the front of the memory", ids=["a", "b", "c"], state={"seen": ["a", "b"]})
    f("new ids keep the order of the ids list; old ones follow in their order", ids=["z", "a", "y"], state={"seen": ["b", "a", "c"]})
    f("duplicates among the new ids are removed (first wins)", ids=["n", "m", "n", "m", "n"], state={"seen": []})
    f("an id that is both old and repeated", ids=["a", "a"], state={"seen": ["a"]})
    f("cap of 2: the rest stays unseen (not in the memory)", ids=["a", "b", "c", "d"], state={"seen": ["x"]}, cap=2)
    f("cap of 0: nothing new, memory unchanged", ids=["a", "b"], state={"seen": ["x"]}, cap=0)
    f("cap larger than the new ids", ids=["a"], state={"seen": []}, cap=5)
    f("default cap MAX_ITEMS=50 of 60 new ids", ids={"$ids": ["i", 60]}, state={"seen": ["old"]}, digest=True)
    f("exactly 50 new ids", ids={"$ids": ["i", 50]}, state={"seen": ["old"]}, digest=True)
    f("51 new ids: 50 are new", ids={"$ids": ["i", 51]}, state={"seen": ["old"]}, digest=True)
    f("memory cut at SEEN_MAX: 2000 old + 5 new keeps the 5 and 1995 old", ids=["n0", "n1", "n2", "n3", "n4"],
      state={"seen": {"$ids": ["o", 2000]}}, digest=True)
    f("memory already above SEEN_MAX with no new ids is cut anyway", ids=[], state={"seen": {"$ids": ["o", 2100]}}, digest=True)
    f("extra state keys are kept on a later poll", ids=["a", "b"], state={"seen": ["a"], "other": 1})
    f("state without seen: everything is new, other keys kept", ids=["a"], state={"other": [1, 2]})
    f("state keys order: seen keeps its place when it exists", ids=["q"], state={"z": 1, "seen": ["a"], "a": 2})
    f("seen missing: the key is added at the end", ids=["q"], state={"z": 1, "a": 2})
    f("non-ASCII ids", ids=["caf\u00e9", "\U0001F600", "e\u0301"], state={"seen": ["caf\u00e9"]})
    f("ids differing only by case or normalisation are different", ids=["A", "a", "e\u0301", "\u00e9"], state={"seen": []})
    f("empty-string id counts as an id", ids=["", "a"], state={"seen": ["a"]})
    f("cap applies after dedupe", ids=["a", "a", "b", "b", "c"], state={"seen": []}, cap=2)
    f("old seen holds duplicates: they stay (only new ids are deduped)", ids=["n"], state={"seen": ["a", "a", "b"]})
    f("an old id repeated in seen that is also in ids: not new, old kept as is", ids=["a"], state={"seen": ["a", "a"]})
    f("seen with a non-string member (never produced by poll; stays opaque)", ids=["a", "1"], state={"seen": [1, "a"]})
    f("state is a falsy empty dict vs None differ", ids=["a"], state={})
    f("cap 1000 over 3000 new ids and SEEN_MAX", ids={"$ids": ["i", 3000]}, state={"seen": []}, cap=1000, digest=True)
    f("state seen is a string (never produced): set of characters", ids=["a", "x"], state={"seen": "abc"})
    f("memory of exactly SEEN_MAX stays, new id pushes the last one out", ids=["new"], state={"seen": {"$ids": ["o", 2000]}}, digest=True)
    f("state is not a dict: AttributeError", ids=["a"], state=[1])

    # --- _filter_lines
    g = lambda why, text, ignore=(): c.add(why, {"fn": "_filter_lines", "text": text, "ignore": list(ignore)}, "lines")  # noqa: E731
    g("empty text", "")
    g("blank and whitespace-only lines vanish", "\n  \n\t\n \u00a0 \n\u3000\n")
    g("runs of whitespace collapse to one space, ends trimmed", "  a   b\t\tc  \n d \t e ")
    g("splitlines separators: CR, VT, FF, FS, GS, RS, NEL, LS, PS", "a\rb\x0bc\x0cd\x1ce\x1df\x1eg\x85h\u2028i\u2029j")
    g("CRLF is one separator", "a\r\nb\r\n\r\nc")
    g("no trailing newline needed", "one\ntwo")
    g("split() strips Unicode spaces: NBSP, ideographic, em space, thin space, hair space, narrow NBSP", "x\u00a0\u00a0y\u3000z\u2003w\u2009v\u200au\u202fs")
    g("zero-width space is not whitespace to split()", "a\u200bb  c")
    g("BOM and soft hyphen are not whitespace", "\ufeffa \u00adb")
    g("U+180E (Mongolian vowel separator) is not whitespace in Unicode 15", "a\u180eb c")
    g("NEL inside a line splits it (splitlines), U+0085 is also whitespace", "a\x85b")
    g("tabs and form feed inside a line", "a\tb\x0cc")  # FF is a splitlines boundary: 'a\tb' and 'c'
    g("ignore: plain substring, case-insensitive", "Cookie banner\nPrice 10\nprice 20", ["price"])
    g("ignore: several patterns, any one drops the line", "a1\nb2\nc3\nd4", ["^a", "3$"])
    g("ignore: re.search not match (anywhere in the line)", "xxabcxx\nxx", ["abc"])
    g("ignore: matched against the collapsed line", "foo   bar\nfoo bar baz", ["foo bar$"])
    g("ignore: anchors and the collapsed text", "  start of line  ", ["^start"])
    g("ignore: \\d is Unicode (Arabic-Indic digits)", "total \u0661\u0662\u0663\ntotal abc", [r"\d+"])
    g("ignore: \\w matches letters of any script", "\u00e9\u00e8\nplain ascii!", [r"^\w+$"])
    g("ignore: \\s inside a collapsed line is only ' '", "a\u00a0b\na b", [r"a\sb"])
    g("ignore: \\b word boundary with accents", "caf\u00e9 x\ncafe x", [r"\bcaf\b"])
    g("ignore: re.I folds the Kelvin sign onto k", "Work\nWor\u212a\nwor", ["work"])
    g("ignore: re.I folds the long s onto s", "mess\nme\u017f\u017f\nmef", ["mess"])
    g("ignore: re.I and capital dotted I (U+0130) vs i", "\u0130stanbul\nistanbul\nISTANBUL", ["istanbul"])
    g("ignore: re.I and dotless i (U+0131) vs I", "\u0131stanbul\nIstanbul", ["istanbul"])
    g("ignore: re.I and the pattern with the dotted capital I", "istanbul\n\u0130stanbul", ["\u0130stanbul"])
    g("ignore: sharp s vs SS: not equal under re.I", "Stra\u00dfe\nSTRASSE\nstrasse", ["strasse"])
    g("ignore: capital sharp s (U+1E9E) vs lower sharp s", "Stra\u1e9ee\nStra\u00dfe", ["stra\u00dfe"])
    g("ignore: sigma forms fold together under re.I", "\u03c3\u03bf\u03c6\u03bf\u03c2\n\u03a3\u039f\u03a6\u039f\u03a3\n\u03c3\u03bf\u03c6\u03bf\u03c3", ["\u03c3\u03bf\u03c6\u03bf\u03c3"])
    g("ignore: Greek final sigma pattern", "\u03a3\u039f\u03a6\u039f\u03a3\n\u03c3\u03bf\u03c6\u03bf\u03c3", ["\u03c3\u03bf\u03c6\u03bf\u03c2"])
    g("ignore: micro sign vs Greek mu", "\u00b5m\n\u03bcm\n\u039cm", ["\u03bcm"])
    g("ignore: Turkish dotless/dotted pairs in the pattern", "KIZ\nkiz\nk\u0131z", ["k\u0131z"])
    g("ignore: lookahead", "foobar\nfoobaz\nbarfoo", [r"foo(?=bar)"])
    g("ignore: negative lookbehind", "xfoo\nfoo\n yfoo", [r"(?<!x)foo"])
    g("ignore: backreference", "abab\nabba\naa", [r"(ab)\1"])
    g("ignore: named group and backreference", "abab\nabba", [r"(?P<x>a)b(?P=x)"])
    g("ignore: inline flags (?s) (?x) (?i)", "ABC\nabc", [r"(?-i:abc)"])
    g("ignore: dot does not span: lines never hold newlines, so . matches all other chars", "a.b\na\u2028b", [r"a.b"])
    g("ignore: $ matches before nothing special in a collapsed line", "abc\nabc d", [r"abc$"])
    g("ignore: empty pattern matches every line", "a\nb", [""])
    g("ignore: empty list keeps everything", "a\nb\n\nc", [])
    g("ignore: pattern that matches nothing", "a\nb", [r"zzz"])
    g("ignore: character class with Unicode range", "\u0410\u0411\u0412\nabc", ["[\u0410-\u042f]"])
    g("ignore: possessive and atomic groups (3.11+)", "aaab\naaa", [r"a++b", r"(?>a+)b"])
    g("ignore: very small repeat counts", "ab\naab\naaab", [r"^a{2}b$"])
    g("ignore: unicode escapes in the pattern", "caf\u00e9\ncafe", [r"caf\u00e9"])
    g("ignore: \\Z and \\A", "abc\nabc d", [r"abc\Z", r"\Aabd"])
    g("ignore: invalid pattern raises re.error", "abc", ["("])
    g("ignore: pattern not reached when the list is empty even if the text is empty", "", ["("])
    g("ignore: invalid pattern is raised only when a line is searched", "\n\n", ["("])
    g("ignore: bad escape raises re.error", "abc", ["\\q"])
    g("ignore: lookbehind of variable width raises re.error", "abc", ["(?<=a+)b"])
    g("ignore: pattern is not a str: TypeError", "abc", [5])
    g("order of lines and duplicates are kept", "b\na\nb\na")
    g("emoji and ZWJ sequences stay", "\U0001F468\u200d\U0001F469\u200d\U0001F467  x")
    g("NUL and control characters are not whitespace (except those split() knows)", "a\x00b\x01c \x1fd\x1b[0m")
    g("lone surrogate stays", "a\ud800b  c")
    g("long line collapses", "w " * 50 + "end")

    # --- describe_item
    d = lambda why, item: c.add(why, {"fn": "describe_item", "item": item}, "describe")  # noqa: E731
    d("not a dict: empty", "text")
    d("None", None)
    d("list", [{"subject": "x"}])
    d("int", 5)
    d("empty dict", {})
    d("subject first", {"subject": "Hello", "slot": "s", "url": "u", "chat": "c", "id": "i", "time": "t", "count": 3})
    d("slot before url", {"slot": "Monday 2026-12-07 08:00", "url": "u", "id": "i"})
    d("url before chat", {"url": "https://example.com/p?q=1", "chat": "c"})
    d("chat before id", {"chat": "@chan", "id": "7"})
    d("id before time", {"id": "abc", "time": "2026-12-07T08:00:00+02:00"})
    d("time alone", {"time": "2026-12-07T08:00:00+02:00"})
    d("empty subject falls through", {"subject": "", "id": "i"})
    d("None subject falls through", {"subject": None, "url": "u"})
    d("zero id is falsy and falls through", {"id": 0, "time": "t"})
    d("False and empty list fall through", {"subject": False, "slot": [], "chat": {}, "id": "x"})
    d("chat 0 falls through to count", {"chat": 0, "count": 4})
    d("count alone", {"count": 7})
    d("count zero: empty", {"count": 0})
    d("count with unrelated keys only", {"count": 2, "text": "ignored"})
    d("only unrelated keys: empty", {"text": "x", "ids": ["a"]})
    d("value cut to 80 characters", {"subject": "x" * 100})
    d("exactly 80 characters", {"subject": "y" * 80})
    d("81 characters", {"subject": "z" * 81})
    d("80 code points, not bytes or UTF-16 units", {"subject": "\U0001F600" * 90})
    d("combining marks are counted as code points", {"subject": "e\u0301" * 50})
    d("non-str value: str() of an int", {"id": 12345})
    d("non-str value: str() of a float", {"id": 1.5})
    d("non-str value: True", {"id": True})
    d("non-str value: list repr", {"url": ["a", 1]})
    d("non-str value: dict repr", {"url": {"a": "b"}})
    d("non-str value: None inside list repr", {"slot": [None, True]})
    d("count as string", {"count": "3"})
    d("count as float", {"count": 2.0})
    d("Unicode subject", {"subject": "Gr\u00fc\u00dfe \u2014 \u65e5\u672c\u8a9e"})
    d("newline in subject is kept", {"subject": "a\nb"})
    d("poll item of gmail", {"id": "18c", "subject": "Hi", "from": "a@b.c"})
    d("poll item of a batch", {"ids": ["a", "b"], "count": 2, "text": "t"})
    d("poll item of web.change", {"url": "https://x.example/", "added": ["a"], "removed": [], "text": "a"})
    d("poll item of telegram.new", {"chat": "@c", "count": 3, "text": "t", "more": False, "last_id": 9})
    return c.items


FAMILIES.append(Family(
    "watch_triggers", "triggers._fresh(ids, state, cap); triggers._filter_lines(text, ignore); triggers.describe_item(item); module constants",
    "src/assistant_bridge/watch/triggers.py: _fresh, _filter_lines, describe_item, SEEN_MAX, MAX_ITEMS, GMAIL_PER_POLL, REGEX_TIMEOUT, "
    "LATE_LIMIT, WEB_TEXT_MAX; pipeline.py: IO_MAX, _DOT; engine.py: TRANSIENT, REFUSED and the timing constants",
    "input.fn picks the function. _fresh with digest=true returns the memory as {len, head, tail, sha256 of the ids joined by newline} and "
    "the new ids as {len, head, tail}. A raising function is {error, error_type} (re.error is class `error`).",
    triggers_cases, run_triggers))


# ===================================================================================================== watch_time.json

ALL_DAYS = list(ws.DAYS)


def at_trigger(*slots: str, days: list[str] | None = None) -> dict:
    return {"type": "time.at", "at": list(slots), "days": ALL_DAYS if days is None else days}


def every_trigger(minutes: Any) -> dict:
    return {"type": "time.every", "minutes": minutes}


def run_time(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "_every":
        return list(trig._every(inp["trigger"], inp.get("state"), datetime.fromisoformat(inp["now"])))
    if fn == "_at":
        return list(trig._at(inp["trigger"], inp.get("state"), datetime.fromisoformat(inp["now"]), inp["tz"]))
    if fn == "zone":
        z = zone(inp["name"])
        at = datetime.fromisoformat(inp["at"])
        local = at.astimezone(z)
        return {"class": type(z).__name__, "isoformat": local.isoformat(), "offset_seconds": local.utcoffset().total_seconds(),
                "tzname": local.tzname()}
    raise ValueError(fn)


def at_instant_fires(t: dict, state: dict | None, now_utc: datetime, tz_name: str) -> bool:
    """What `_at` would decide if it compared instants (UTC) instead of wall clocks: only used to annotate `why`."""
    tz = zone(tz_name)
    now = now_utc.astimezone(tz)
    due = None
    for day_offset in (1, 0):
        day = (now - timedelta(days=day_offset)).date()
        if ws.DAYS[day.weekday()] not in t["days"]:
            continue
        for slot_text in t["at"]:
            hh, mm = map(int, slot_text.split(":"))
            slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            if slot.astimezone(UTC) <= now_utc:
                due = slot
    if due is None:
        return False
    key = due.strftime("%Y-%m-%d %H:%M")
    if state is None or state.get("last", "") >= key:
        return False
    return not (now_utc - due.astimezone(UTC) > trig.LATE_LIMIT)


ZONES = ["Europe/Nicosia", "Europe/Athens", "Europe/Berlin", "America/New_York", "Asia/Kolkata", "Australia/Adelaide"]


def transitions(tz_name: str, year: int = 2026) -> list[tuple[datetime, int, int]]:
    """(UTC instant, offset before, offset after in seconds) of every offset change in the year, found by scanning."""
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz_name)
    out, t = [], datetime(year, 1, 1, tzinfo=UTC)
    prev = t.astimezone(z).utcoffset()
    while t.year == year:
        t += timedelta(minutes=30)
        cur = t.astimezone(z).utcoffset()
        if cur != prev:
            out.append((t, int(prev.total_seconds()), int(cur.total_seconds())))
            prev = cur
    return out


def iso(dt: datetime) -> str:
    return dt.isoformat()


def time_cases() -> list[dict]:
    c = Cases("time")

    # ---------------------------------------------------------------- zone()
    zz = lambda why, name, at: c.add(why, {"fn": "zone", "name": name, "at": at}, "zone")  # noqa: E731
    zz("UTC is the fixed timezone.utc, not a ZoneInfo", "UTC", "2026-12-08T10:00:00+00:00")
    zz("Etc/UTC goes through ZoneInfo (class differs, offsets equal)", "Etc/UTC", "2026-12-08T10:00:00+00:00")
    zz("Europe/Nicosia in winter (EET, +02:00)", "Europe/Nicosia", "2026-12-08T10:00:00+00:00")
    zz("Europe/Nicosia in summer (EEST, +03:00)", "Europe/Nicosia", "2026-07-08T10:00:00+00:00")
    zz("Asia/Kolkata +05:30 without DST", "Asia/Kolkata", "2026-07-08T10:00:00+00:00")
    zz("Australia/Adelaide in January (ACDT +10:30)", "Australia/Adelaide", "2026-01-08T10:00:00+00:00")
    zz("Australia/Adelaide in July (ACST +09:30)", "Australia/Adelaide", "2026-07-08T10:00:00+00:00")
    zz("America/New_York in winter", "America/New_York", "2026-12-08T10:00:00+00:00")
    zz("input offset other than UTC is converted", "Europe/Berlin", "2026-12-08T10:00:00+05:00")
    zz("a name that does not exist: ZoneInfoNotFoundError", "Mars/Olympus", "2026-12-08T10:00:00+00:00")
    zz("'UTC' is special, 'GMT' is a ZoneInfo", "GMT", "2026-12-08T10:00:00+00:00")

    # ---------------------------------------------------------------- _every
    e = lambda why, minutes, state, now, sub="every": c.add(why, {"fn": "_every", "trigger": every_trigger(minutes), "state": state, "now": now}, sub)  # noqa: E731
    N = "2026-12-08T10:00:00+00:00"
    e("first call, no state: schedules now + period (state None)", 15, None, N)
    e("first call, state {} (no next): same as None", 15, {}, N)
    e("first call, state with next null: same as None", 15, {"next": None}, N)
    e("first call drops other state keys", 15, {"foo": 1}, N)
    e("float minutes 2.5 on first call", 2.5, None, N)
    e("minutes 1440 (a day)", 1440, None, N)
    e("minutes 10080 (a week)", 10080, None, N)
    e("minutes 0.5 (30 s)", 0.5, None, N)
    e("minutes 1/3 (20 s)", 1 / 3, None, N)
    e("minutes 0.1 (6 s)", 0.1, None, N)
    e("minutes 0.0001 rounds to 6 ms", 0.0001, None, N)
    e("minutes 1e-9: rounds to 0 microseconds, period zero (first call fine)", 1e-9, None, N)
    e("seconds are kept on first call (timespec seconds)", 5, None, "2026-12-08T10:00:07+00:00")
    e("microseconds dropped by isoformat(timespec=seconds), not rounded", 5, None, "2026-12-08T10:00:07.999999+00:00")
    e("now with offset +02:00 keeps the offset in the state", 15, None, "2026-12-08T10:00:00+02:00")
    e("now with offset +05:30", 15, None, "2026-12-08T10:00:00+05:30")
    e("now with a negative offset -03:30", 15, None, "2026-12-08T10:00:00-03:30")
    e("not due yet: state returned as it was", 15, {"next": "2026-12-08T10:00:01+00:00"}, N)
    e("not due: extra state keys kept (same object)", 15, {"next": "2026-12-08T10:00:01+00:00", "x": 1}, N)
    e("not due by one microsecond", 15, {"next": "2026-12-08T10:00:00.000001+00:00"}, N)
    e("due exactly now fires", 15, {"next": N}, N)
    e("due one second ago fires, next from due", 15, {"next": "2026-12-08T09:59:59+00:00"}, N)
    e("fires: item time is now, next is due + k*period", 15, {"next": "2026-12-08T09:50:00+00:00"}, N)
    e("exact multiple of the period late: still one more period ahead", 15, {"next": "2026-12-08T09:30:00+00:00"}, N)
    e("one period late (due 10:00 - 15 min)", 15, {"next": "2026-12-08T09:45:00+00:00"}, N)
    e("missed ticks collapse into one run (3.5 periods late)", 10, {"next": "2026-12-08T09:25:00+00:00"}, N)
    e("missed a whole day of 5-minute ticks", 5, {"next": "2026-12-07T10:00:00+00:00"}, N)
    e("missed a year", 60, {"next": "2025-12-08T10:00:00+00:00"}, N)
    e("float period 2.5 min, 7 min late", 2.5, {"next": "2026-12-08T09:53:00+00:00"}, N)
    e("float period 2.5 min, exactly 3 periods late (7.5 min)", 2.5, {"next": "2026-12-08T09:52:30+00:00"}, N)
    e("float ratio: 0.1 min period (6 s), 18 s late is exactly 3.0", 0.1, {"next": "2026-12-08T09:59:42+00:00"}, N)
    e("float ratio: 1/3 min period (20 s), 60 s late is exactly 3.0", 1 / 3, {"next": "2026-12-08T09:59:00+00:00"}, N)
    e("float ratio: 1/3 min period, 59.999999 s late truncates to 2", 1 / 3, {"next": "2026-12-08T09:59:00.000001+00:00"}, N)
    e("period 0.7 min (42 s), 126 s late", 0.7, {"next": "2026-12-08T09:57:54+00:00"}, N)
    e("period 0.3 min (18 s), 54 s late", 0.3, {"next": "2026-12-08T09:59:06+00:00"}, N)
    e("period 1e-4 min (6 ms) over a day: int() of a large float ratio", 0.0001, {"next": "2026-12-07T10:00:00+00:00"}, N)
    e("integer minutes as int type", 7, {"next": "2026-12-08T09:00:00+00:00"}, N)
    e("minutes as float 7.0 behaves like 7", 7.0, {"next": "2026-12-08T09:00:00+00:00"}, N)
    e("microseconds in the state next: due before now fires, output drops them", 15, {"next": "2026-12-08T09:59:59.5+00:00"}, N)
    e("microseconds in now: seconds are cut in the item time", 15, {"next": "2026-12-08T09:00:00+00:00"}, "2026-12-08T10:00:00.999999+00:00")
    e("state next in another offset is compared as an instant (different tzinfo)", 15, {"next": "2026-12-08T12:00:00+02:00"}, N)
    e("state next in another offset, due: result offset is that of the state", 15, {"next": "2026-12-08T11:30:00+02:00"}, N)
    e("state next with Z suffix parses (3.11+)", 15, {"next": "2026-12-08T09:50:00Z"}, N)
    e("state next with a space separator", 15, {"next": "2026-12-08 09:50:00+00:00"}, N)
    e("state next date only (naive): comparing with an aware now is a TypeError", 15, {"next": "2026-12-08"}, N)
    e("state next naive datetime: TypeError", 15, {"next": "2026-12-08T09:50:00"}, N)
    e("now naive and state next aware: TypeError", 15, {"next": "2026-12-08T09:50:00+00:00"}, "2026-12-08T10:00:00")
    e("both naive: works, outputs without an offset", 15, {"next": "2026-12-08T09:50:00"}, "2026-12-08T10:00:00")
    e("naive first call has no offset in the state", 15, None, "2026-12-08T10:00:00")
    e("state next garbage: ValueError", 15, {"next": "soon"}, N)
    e("state next empty string: ValueError", 15, {"next": ""}, N)
    e("state next a number: TypeError", 15, {"next": 5}, N)
    e("period zero seconds (minutes 0), not due: fine", 0, {"next": "2026-12-08T10:00:01+00:00"}, N)
    e("period zero (minutes 0) and due: ZeroDivisionError", 0, {"next": "2026-12-08T09:00:00+00:00"}, N)
    e("period zero on first call: fine, next == now", 0, None, N)
    e("negative period on first call: next is in the past", -5, None, N)
    e("negative period and due: negative ratio, int() truncates toward zero", -5, {"next": "2026-12-08T09:00:00+00:00"}, N)
    e("minutes as text: TypeError", "15", None, N)
    e("minutes null: TypeError", None, None, N)
    e("minutes True behaves as 1", True, None, N)
    e("leap day: 28 Feb to 29 Feb 2028 by a day period", 1440, {"next": "2028-02-28T10:00:00+00:00"}, "2028-02-29T10:00:00+00:00")
    e("leap day: not a leap year, 28 Feb to 1 Mar 2027", 1440, {"next": "2027-02-28T10:00:00+00:00"}, "2027-03-01T10:00:00+00:00")
    e("year end rollover", 60, {"next": "2026-12-31T23:30:00+00:00"}, "2027-01-01T00:10:00+00:00")
    e("midnight boundary exactly", 30, {"next": "2026-12-08T23:30:00+00:00"}, "2026-12-09T00:00:00+00:00")
    e("far future overflow: OverflowError", 1440, {"next": "9999-12-31T00:00:00+00:00"}, "9999-12-31T23:59:59+00:00")
    e("huge period overflows on the first call", 1e12, None, N)
    e("period of a week, missed by 3 weeks plus a day", 10080, {"next": "2026-11-16T09:00:00+00:00"}, N)
    e("state next far in the future by a clock change: not due", 15, {"next": "2030-01-01T00:00:00+00:00"}, N)
    e("DST does not matter: an offset-aware fixed +02:00 state across 29 Mar 2026", 120, {"next": "2026-03-29T00:00:00+02:00"}, "2026-03-29T05:00:00+03:00")

    # ---------------------------------------------------------------- _at: explicit
    a = lambda why, trigger, state, now, tz="Europe/Nicosia", sub="at": c.add(why, {"fn": "_at", "trigger": trigger, "state": state, "now": now, "tz": tz}, sub)  # noqa: E731
    # Europe/Nicosia is +02:00 on 2026-12-08: 10:00 UTC = 12:00 local
    a("baseline: state None and a slot already past today: records it, no run", at_trigger("08:00"), None, "2026-12-08T10:00:00+00:00")
    a("state None and nothing due yet: state {} (no baseline)", at_trigger("18:00"), None, "2026-12-08T10:00:00+00:00")
    a("state None and no slot due, then the next poll with {} fires a past slot at once", at_trigger("18:00"), {}, "2026-12-09T16:30:00+00:00")
    a("state {} and a slot due and recent: fires", at_trigger("12:00"), {}, "2026-12-08T10:00:30+00:00")
    a("fires: slot text, timezone and time of now (local offset)", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T10:00:30+00:00")
    a("slot equals now exactly: fires (slot <= now)", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T10:00:00+00:00")
    a("one second before the slot: not due", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T09:59:59+00:00")
    a("state last equal to the key: no run, state unchanged content", at_trigger("12:00"), {"last": "2026-12-08 12:00"}, "2026-12-08T10:01:00+00:00")
    a("state last later than the key: kept (max)", at_trigger("12:00"), {"last": "2026-12-08 13:00"}, "2026-12-08T10:01:00+00:00")
    a("state last in the far future string", at_trigger("12:00"), {"last": "9999"}, "2026-12-08T10:01:00+00:00")
    a("state last is a non-date string that sorts low", at_trigger("12:00"), {"last": "!"}, "2026-12-08T10:01:00+00:00")
    a("state last is a string that sorts high ('a')", at_trigger("12:00"), {"last": "a"}, "2026-12-08T10:01:00+00:00")
    a("state last empty string behaves as missing", at_trigger("12:00"), {"last": ""}, "2026-12-08T10:01:00+00:00")
    a("state last is an int: TypeError on comparing str and int", at_trigger("12:00"), {"last": 5}, "2026-12-08T10:01:00+00:00")
    a("state last is null: TypeError", at_trigger("12:00"), {"last": None}, "2026-12-08T10:01:00+00:00")
    a("other state keys are dropped when it fires", at_trigger("12:00"), {"last": "2026-12-07 12:00", "x": 1}, "2026-12-08T10:01:00+00:00")
    a("other state keys are kept when nothing is due (copy of state)", at_trigger("18:00"), {"last": "2026-12-07 18:00", "x": 1}, "2026-12-08T10:01:00+00:00")
    a("other state keys dropped when the key equals last", at_trigger("12:00"), {"last": "2026-12-08 12:00", "x": 1}, "2026-12-08T10:01:00+00:00")
    # LATE_LIMIT edges: slot 08:00 local = 06:00 UTC in winter
    for hhmmss, why in (("08:59:59", "1 s short of one hour"), ("10:59:59", "just inside the 3 h limit"),
                        ("11:00:00", "exactly 3 h: not late (> is strict)"), ("11:00:00.000001", "1 microsecond past 3 h: late"),
                        ("11:00:01", "1 s past 3 h: late"), ("11:00:59", "59 s past 3 h"), ("11:01:00", "1 min past 3 h"),
                        ("15:00:00", "7 h late"), ("23:59:59", "late in the evening")):
        a(f"LATE_LIMIT edge, slot 08:00 and now {hhmmss} local: {why}", at_trigger("08:00"), {"last": "2026-12-07 08:00"},
          f"2026-12-08T{hhmmss}+02:00")
    a("late slot with state None: baseline, not a run", at_trigger("08:00"), None, "2026-12-08T10:00:00+02:00")
    a("late slot with old state: no run but the key advances", at_trigger("08:00"), {"last": "2026-12-01 08:00"}, "2026-12-08T20:00:00+02:00")
    a("yesterday's late slot just after midnight: fires", at_trigger("23:00"), {"last": "2026-12-06 23:00"}, "2026-12-08T00:30:00+02:00")
    a("yesterday's slot beyond the limit after midnight: no run", at_trigger("20:00"), {"last": "2026-12-06 20:00"}, "2026-12-08T00:30:00+02:00")
    a("slot 23:59 and now 00:00:00 next day", at_trigger("23:59"), {"last": "2026-12-06 23:59"}, "2026-12-08T00:00:00+02:00")
    a("slot 00:00 and now 00:00:00 exactly", at_trigger("00:00"), {"last": "2026-12-06 00:00"}, "2026-12-08T00:00:00+02:00")
    a("slot 00:00 and now 23:59:59 the day before: not yet", at_trigger("00:00"), {"last": "2026-12-06 00:00"}, "2026-12-07T23:59:59+02:00")
    a("slot 00:00 fires 1 s after midnight", at_trigger("00:00"), {"last": "2026-12-06 00:00"}, "2026-12-08T00:00:01+02:00")
    a("midnight in UTC while local is 02:00: the slot is local", at_trigger("00:00"), {"last": "2026-12-06 00:00"}, "2026-12-07T22:00:00+00:00")
    a("slot list is in time order: both past, last in the list wins (later one)", at_trigger("07:30", "18:45"), {"last": "2026-12-07 18:45"}, "2026-12-08T20:00:00+02:00")
    a("slot list NOT in time order: the last one in the LIST wins, not the latest in time", at_trigger("18:45", "07:30"), {"last": "2026-12-07 18:45"}, "2026-12-08T20:00:00+02:00")
    a("unsorted slots, 07:30 first in time but last in list, and both within 3 h of now fails", at_trigger("18:45", "07:30"), {"last": "2026-12-07 18:45"}, "2026-12-08T19:00:00+02:00")
    a("duplicate slots", at_trigger("12:00", "12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T12:01:00+02:00")
    a("several slots, only the earlier is past", at_trigger("08:00", "20:00"), {"last": "2026-12-07 20:00"}, "2026-12-08T09:00:00+02:00")
    a("yesterday's 20:00 and today's 08:00 both past: today's wins (iteration order)", at_trigger("08:00", "20:00"), {"last": "2026-12-06 20:00"}, "2026-12-08T09:00:00+02:00")
    a("yesterday's slots only, today none yet: due is yesterday's last in list", at_trigger("08:00", "20:00"), {"last": "2026-12-06 20:00"}, "2026-12-08T07:00:00+02:00")
    a("slot with no leading zero '8:05'", at_trigger("8:05"), {"last": "2026-12-07 08:05"}, "2026-12-08T08:06:00+02:00")
    a("slot '08:5'", at_trigger("08:5"), {"last": "2026-12-07 08:05"}, "2026-12-08T08:06:00+02:00")
    a("slot with underscore digits '0_8:30' (int() accepts it)", at_trigger("0_8:30"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot with Arabic-Indic digits (int() accepts them)", at_trigger("\u0660\u0668:\u0663\u0660"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot with fullwidth digits", at_trigger("\uff10\uff18:\uff13\uff10"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot with spaces ' 8 : 30 '", at_trigger(" 8 : 30 "), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot with plus sign '+8:30'", at_trigger("+8:30"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '24:00': ValueError from datetime", at_trigger("24:00"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '12:60': ValueError", at_trigger("12:60"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '-1:30': ValueError", at_trigger("-1:30"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '08:30:15': too many values to unpack", at_trigger("08:30:15"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '8': not enough values to unpack", at_trigger("8"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot '': ValueError", at_trigger(""), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot 'ab:cd': ValueError", at_trigger("ab:cd"), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("slot is an int: AttributeError", at_trigger(830), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    a("no slots: nothing due", at_trigger(), None, "2026-12-08T10:00:00+00:00")
    a("a bad slot is not even parsed when the day is filtered out (2026-12-08 is a Tuesday)", at_trigger("24:99", days=["mon"]), {"last": "2026-12-07 08:30"}, "2026-12-08T08:31:00+02:00")
    # days filters (2026-12-07 is a Monday)
    a("days: Monday only, now Monday after the slot", at_trigger("08:00", days=["mon"]), {"last": "2026-11-30 08:00"}, "2026-12-07T08:10:00+02:00")
    a("days: Monday only, now Tuesday morning: yesterday's slot is within 3 h? no, 08:00 + 3 h < 08:10 next day", at_trigger("08:00", days=["mon"]), {"last": "2026-11-30 08:00"}, "2026-12-08T08:10:00+02:00")
    a("days: Monday 23:00 slot, now Tuesday 00:30: fires through yesterday", at_trigger("23:00", days=["mon"]), {"last": "2026-11-30 23:00"}, "2026-12-08T00:30:00+02:00")
    a("days: Tuesday only, now Monday 23:30 local: not due", at_trigger("08:00", days=["tue"]), {"last": "2026-12-01 08:00"}, "2026-12-07T23:30:00+02:00")
    a("days: empty list never fires", at_trigger("08:00", days=[]), None, "2026-12-08T10:00:00+00:00")
    a("days: empty list with state keeps state", at_trigger("08:00", days=[]), {"last": "x", "y": 1}, "2026-12-08T10:00:00+00:00")
    a("days: weekend only on a weekday", at_trigger("08:00", days=["sat", "sun"]), {"last": "2026-12-06 08:00"}, "2026-12-08T10:00:00+02:00")
    a("days: Sunday slot on a Sunday", at_trigger("08:00", days=["sun"]), {"last": "2026-11-29 08:00"}, "2026-12-06T09:00:00+02:00")
    a("days: capitalised names never match", at_trigger("08:00", days=["Mon", "Tue"]), {"last": "2026-12-07 08:00"}, "2026-12-08T10:00:00+02:00")
    a("days: full names never match", at_trigger("08:00", days=["tuesday"]), {"last": "2026-12-07 08:00"}, "2026-12-08T10:00:00+02:00")
    a("days given as a string: substring test ('tue' in 'tuesday')", at_trigger("08:00", days="tuesday"), {"last": "2026-12-07 08:00"}, "2026-12-08T10:00:00+02:00")
    a("days given as a string: 'mon' in 'monday-ish' but yesterday matters", at_trigger("08:00", days="mon"), {"last": "2026-11-30 08:00"}, "2026-12-07T10:00:00+02:00")
    a("days given as a set-like tuple in JSON is a list: duplicates fine", at_trigger("08:00", days=["tue", "tue"]), {"last": "2026-12-07 08:00"}, "2026-12-08T10:00:00+02:00")
    a("days missing in the trigger: KeyError", {"type": "time.at", "at": ["08:00"]}, None, "2026-12-08T10:00:00+02:00")
    a("at missing in the trigger: KeyError", {"type": "time.at", "days": ALL_DAYS}, None, "2026-12-08T10:00:00+02:00")
    # leap days and calendar edges
    L = "Europe/Nicosia"
    a("leap day: slot on 29 Feb 2028 fires", at_trigger("12:00"), {"last": "2028-02-28 12:00"}, "2028-02-29T10:30:00+00:00", L)
    a("leap day: 1 Mar 2028 00:30, yesterday is 29 Feb (a Tuesday): late slot fires", at_trigger("23:00"), {"last": "2028-02-28 23:00"}, "2028-02-29T22:30:00+00:00", L)
    a("leap day: 1 Mar 2028 yesterday is 29 Feb with days=['tue']", at_trigger("23:00", days=["tue"]), {"last": "2028-02-22 23:00"}, "2028-02-29T22:30:00+00:00", L)
    a("no leap day: 1 Mar 2027 00:30, yesterday is 28 Feb (a Sunday)", at_trigger("23:00", days=["sun"]), {"last": "2027-02-21 23:00"}, "2027-02-28T22:30:00+00:00", L)
    a("29 Feb 2028 is a Tuesday: days filter 'tue'", at_trigger("08:00", days=["tue"]), {"last": "2028-02-22 08:00"}, "2028-02-29T07:00:00+00:00", L)
    a("1 Mar 2100 (2100 is not a leap year)", at_trigger("23:30"), {"last": "2100-02-27 23:30"}, "2100-02-28T22:00:00+00:00", L)
    a("year end: 1 Jan 00:20 with a 23:50 slot on 31 Dec", at_trigger("23:50"), {"last": "2026-12-30 23:50"}, "2026-12-31T22:20:00+00:00", L)
    a("new year slot 00:00 on 1 Jan", at_trigger("00:00"), {"last": "2026-12-31 00:00"}, "2026-12-31T22:00:30+00:00", L)
    a("30 Apr to 1 May boundary", at_trigger("23:00"), {"last": "2026-04-29 23:00"}, "2026-04-30T21:30:00+00:00", L)
    a("year 2038 and beyond are fine (ZoneInfo rules)", at_trigger("08:00"), {"last": "2038-01-18 08:00"}, "2038-01-19T07:00:00+00:00", L)
    a("year 1999 in the past", at_trigger("08:00"), {"last": "1999-01-01 08:00"}, "1999-06-01T07:00:00+00:00", L)
    a("now in a different input offset than the zone", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T17:00:30+07:00", L)
    a("microseconds in now are cut from the item time", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T10:00:30.987654+00:00", L)
    a("time zone UTC (special case): item time has +00:00", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T12:00:30+00:00", "UTC")
    a("time zone Etc/UTC: same output as UTC", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T12:00:30+00:00", "Etc/UTC")
    a("unknown time zone: ZoneInfoNotFoundError", at_trigger("12:00"), None, "2026-12-08T12:00:30+00:00", "Mars/Olympus")
    a("item timezone is the name as given, not the abbreviation", at_trigger("12:00"), {"last": "2026-12-07 12:00"}, "2026-12-08T12:00:30+00:00", "Asia/Kolkata")
    a("Kolkata slot at 08:00 (+05:30) in UTC terms", at_trigger("08:00"), {"last": "2026-12-07 08:00"}, "2026-12-08T02:31:00+00:00", "Asia/Kolkata")
    a("Kolkata: 02:30 UTC is exactly 08:00 local", at_trigger("08:00"), {"last": "2026-12-07 08:00"}, "2026-12-08T02:30:00+00:00", "Asia/Kolkata")
    a("Kolkata: 02:29:59 UTC is 07:59:59 local, not due", at_trigger("08:00"), {"last": "2026-12-07 08:00"}, "2026-12-08T02:29:59+00:00", "Asia/Kolkata")
    a("Adelaide in July (+09:30): slot 09:30", at_trigger("09:30"), {"last": "2026-07-07 09:30"}, "2026-07-08T00:05:00+00:00", "Australia/Adelaide")
    a("Adelaide in January (+10:30): slot 09:30 is 23:00 UTC the day before", at_trigger("09:30"), {"last": "2026-01-07 09:30"}, "2026-01-07T23:05:00+00:00", "Australia/Adelaide")
    a("New York slot 08:00 in winter is 13:00 UTC", at_trigger("08:00"), {"last": "2026-12-07 08:00"}, "2026-12-08T13:05:00+00:00", "America/New_York")

    # ---------------------------------------------------------------- _at: DST sweeps
    for tz_name in ZONES:
        trs = transitions(tz_name)
        if not trs:
            # no DST: one sweep over a day boundary as control
            T = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
            trs = [(T, 0, 0)]
        for T, before, after in trs:
            from zoneinfo import ZoneInfo
            z = ZoneInfo(tz_name)
            label = f"{tz_name} {'gap (clocks forward)' if after > before else 'overlap (clocks back)' if after < before else 'no change (control)'} at {T.strftime('%Y-%m-%d %H:%MZ')}"
            w_old = (T + timedelta(seconds=before)).replace(tzinfo=None)  # wall clock when the change happens, old offset
            w_new = (T + timedelta(seconds=after)).replace(tzinfo=None)
            lo, hi = min(w_old, w_new), max(w_old, w_new)
            if lo == hi:
                lo, hi = w_old, w_old + timedelta(hours=1)
            base = lo.replace(minute=0, second=0)
            slots = sorted({(base + timedelta(minutes=m)).strftime("%H:%M") for m in (-60, -30, 0, 30, 60, 90, 120)})
            wide = at_trigger(*slots)
            inside = (lo + timedelta(minutes=30)).strftime("%H:%M")
            single = at_trigger(inside)
            first_slot_day = (lo - timedelta(days=1)).strftime("%Y-%m-%d")
            sub = f"dst-{tz_name.split('/')[1].lower()}-{T.strftime('%m%d')}"

            def annotate(trigger, state, now_utc):
                py = bool(trig._at(trigger, state, now_utc, tz_name)[0])
                inst = at_instant_fires(trigger, state, now_utc, tz_name)
                return "" if py == inst else f" [INSTANT ARITHMETIC WOULD {'NOT ' if py else ''}FIRE: Python's wall-clock compare differs]"

            # chained: state follows the real outputs
            for trig_name, trigger, step_min, span in (("wide slots", wide, 15, (-120, 180)), ("one slot inside the shifted hour", single, 30, (-180, 300))):
                state = None
                for off in range(span[0], span[1] + 1, step_min):
                    now = T + timedelta(minutes=off)
                    note = annotate(trigger, state, now)
                    c.add(f"{label}: chain, {trig_name} {trigger['at']}, now = change {off:+d} min = local {now.astimezone(z).strftime('%H:%M')}{note}",
                          {"fn": "_at", "trigger": trigger, "state": copy.deepcopy(state), "now": iso(now), "tz": tz_name}, sub)
                    state = trig._at(trigger, state, now, tz_name)[1]
            # independent: an old state, everything eligible
            for off in range(-120, 241, 30):
                now = T + timedelta(minutes=off)
                st = {"last": f"{first_slot_day} 00:00"}
                note = annotate(wide, st, now)
                c.add(f"{label}: independent, old state, wide slots, now = change {off:+d} min{note}",
                      {"fn": "_at", "trigger": wide, "state": st, "now": iso(now), "tz": tz_name}, sub)
            # LATE_LIMIT (3 h) measured across the change: a slot 90 minutes before the shifted hour, now by wall clock
            if after != before:
                slot_wall = lo - timedelta(minutes=90)
                late = at_trigger(slot_wall.strftime("%H:%M"))
                for delta in (150, 179, 180, 181, 210, 240):
                    wall = slot_wall + timedelta(minutes=delta)
                    now = wall.replace(tzinfo=z).astimezone(UTC)
                    st = {"last": f"{first_slot_day} 00:00"}
                    note = annotate(late, st, now)
                    c.add(f"{label}: late limit, slot {late['at'][0]}, now = local {now.astimezone(z).strftime('%H:%M')} (wall clock {delta} min after the slot, real time {int((now - slot_wall.replace(tzinfo=z).astimezone(UTC)).total_seconds() // 60)} min){note}",
                          {"fn": "_at", "trigger": late, "state": st, "now": iso(now), "tz": tz_name}, sub)
    return c.items


FAMILIES.append(Family(
    "watch_time", "triggers._every(t, state, now); triggers._at(t, state, now_utc, tz_name); config.zone(name)",
    "src/assistant_bridge/watch/triggers.py: _every, _at, LATE_LIMIT; src/assistant_bridge/config.py: zone",
    "Python compares and subtracts aware datetimes of the same tzinfo as wall clocks (docs/rust/stage2-bridge.md 7.3 item 5): "
    "the Rust port must use civil arithmetic for `slot <= now` and `now - due > LATE_LIMIT` in _at. Cases whose `why` says "
    "'INSTANT ARITHMETIC WOULD ...' are the ones where instant arithmetic would give another answer. `now` is an ISO string with an "
    "offset; outputs are [items, new_state]. Chained cases (`chain`) feed the previous output state forward from state None. "
    "Needs IANA tzdata with the 2026 rules (tzdata >= 2024.1).",
    time_cases, run_time))


# ==================================================================================================== watch_poll.json

EXC = {"ServiceError": ServiceError, "TimeoutError": asyncio.TimeoutError, "RuntimeError": RuntimeError, "ValueError": ValueError}


def run_poll(inp: dict) -> Any:
    script = copy.deepcopy(inp.get("script", {}))
    calls: dict[str, list] = {"ask": [], "ask_tg": [], "browse": []}

    def reply(kind: str, arg: Any) -> Any:
        calls[kind].append(copy.deepcopy(arg))
        q = script.get(kind, [])
        if not q:
            raise AssertionError(f"unscripted {kind} call")
        r = q.pop(0)
        if isinstance(r, dict) and "$raise" in r:
            raise EXC[r["$raise"]["type"]](r["$raise"]["text"])
        return r

    async def ask(req: dict) -> dict:
        return reply("ask", req)

    async def ask_tg(req: dict) -> dict:
        return reply("ask_tg", req)

    async def browse(url: str) -> dict:
        return reply("browse", url)

    clock = datetime.fromisoformat(inp["clock"])
    out: dict[str, Any] = {}
    try:
        items, mem = asyncio.run(trig.poll(inp["trigger"], copy.deepcopy(inp.get("state")), ask=ask, ask_tg=ask_tg, browse=browse,
                                           tz=inp.get("tz", "Europe/Nicosia"), clock=lambda: clock))
        out["result"] = {"items": items, "state": mem}
    except Exception as e:  # noqa: BLE001
        out["error"], out["error_type"] = str(e), type(e).__name__
    out["calls"] = calls
    unused = {k: len(v) for k, v in script.items() if v}
    if unused:
        out["unused_replies"] = unused
    return out


CLOCK = "2026-12-08T10:00:00+00:00"


def ok(**kw: Any) -> dict:
    return {"ok": True, **kw}


def poll_cases() -> list[dict]:
    c = Cases("poll")

    def p(why: str, trigger: dict, state: Any, script: dict | None = None, clock: str = CLOCK, tz: str | None = None) -> None:
        inp: dict[str, Any] = {"trigger": trigger, "state": state, "script": script or {}, "clock": clock}
        if tz:
            inp["tz"] = tz
        c.add(why, inp, "".join(ch if ch.isascii() and ch.isalnum() else "-" for ch in str(trigger.get("type", "none"))))

    # ---- manual and unknown
    p("manual: no state gives {}", {"type": "manual"}, None)
    p("manual: a state is returned as is", {"type": "manual"}, {"x": 1})
    p("manual: empty state gives a new {}", {"type": "manual"}, {})
    p("unknown type: TriggerError", {"type": "rss.new"}, None)
    p("unknown type with odd text", {"type": "caf\u00e9"}, None)
    p("missing type: KeyError", {"minutes": 5}, None)
    # ---- time.*
    p("time.every first poll", {"type": "time.every", "minutes": 15}, None)
    p("time.every due", {"type": "time.every", "minutes": 15}, {"next": "2026-12-08T09:50:00+00:00"})
    p("time.every not due", {"type": "time.every", "minutes": 15}, {"next": "2026-12-08T10:05:00+00:00"})
    p("time.at fires in the zone's offset", at_trigger("12:00") | {"type": "time.at"}, {"last": "2026-12-07 12:00"}, clock="2026-12-08T10:00:10+00:00")
    p("time.at with the tz argument UTC", at_trigger("10:00") | {"type": "time.at"}, {"last": "2026-12-07 10:00"}, clock="2026-12-08T10:00:10+00:00", tz="UTC")
    p("time.at with another zone", at_trigger("09:00") | {"type": "time.at"}, {"last": "2026-12-07 09:00"}, clock="2026-12-08T03:35:00+00:00", tz="Asia/Kolkata")
    # ---- gmail.new
    G = {"type": "gmail.new", "query": "in:inbox", "every_minutes": 5.0, "batch": False}
    GB = {**G, "batch": True}
    p("gmail first poll: baseline of every id, one request", G, None, {"ask": [ok(ids=["a", "b", "c"])]})
    p("gmail first poll of nothing", G, None, {"ask": [ok(ids=[])]})
    p("gmail first poll without ids key", G, None, {"ask": [ok()]})
    p("gmail first poll with 150 ids in the reply", G, None, {"ask": [ok(ids={"$ids": ["m", 150]})]})
    p("gmail nothing new", G, {"seen": ["a", "b"]}, {"ask": [ok(ids=["a", "b"])]})
    p("gmail non-str ids are dropped", G, {"seen": []}, {"ask": [ok(ids=["a", 5, None, ["x"], {"id": "q"}, "b"]), ok(items=[{"id": "a"}, {"id": "b"}])]})
    p("gmail one new email: meta merged, id first", G, {"seen": ["a"]}, {"ask": [ok(ids=["b", "a"]), ok(items=[{"id": "b", "subject": "Hi", "from": "x@y.z", "date": "Tue"}])]})
    p("gmail meta without the id: item is just the id", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok(items=[])]})
    p("gmail meta with non-dict entries are ignored", G, {"seen": []}, {"ask": [ok(ids=["a", "b"]), ok(items=["x", None, {"id": "b", "subject": "S"}, 5])]})
    p("gmail meta missing items key", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok()]})
    p("gmail meta items null: TypeError (not iterable)", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok(items=None)]})
    p("gmail meta item with key order and an 'id' that differs is overridden by the id", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok(items=[{"subject": "S", "id": "a", "z": 1, "a": 2}])]})
    p("gmail meta duplicates: last one in by_id wins", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok(items=[{"id": "a", "subject": "first"}, {"id": "a", "subject": "second"}])]})
    p("gmail Unicode subject", G, {"seen": []}, {"ask": [ok(ids=["a"]), ok(items=[{"id": "a", "subject": "Gr\u00fc\u00dfe \U0001F600", "from": "zo\u00eb@example.com"}])]})
    p("gmail 25 new emails, one run per email: capped at GMAIL_PER_POLL 20, the rest stays unseen", G, {"seen": ["old"]}, {"ask": [ok(ids={"$ids": ["n", 25]}), ok(items=[])]})
    p("gmail 25 new emails, batch: all 25 in one item", GB, {"seen": ["old"]}, {"ask": [ok(ids={"$ids": ["n", 25]}), ok(text="TEXT")]})
    p("gmail 60 new emails, batch: capped at MAX_ITEMS 50", GB, {"seen": ["old"]}, {"ask": [ok(ids={"$ids": ["n", 60]}), ok(text="T")]})
    p("gmail batch: item has ids, count and text", GB, {"seen": []}, {"ask": [ok(ids=["a", "b"]), ok(text="body")]})
    p("gmail batch without text: empty text", GB, {"seen": []}, {"ask": [ok(ids=["a"]), ok()]})
    p("gmail batch with nothing new makes no show request", GB, {"seen": ["a"]}, {"ask": [ok(ids=["a"])]})
    p("gmail batch missing key batch in the trigger: KeyError", {"type": "gmail.new", "query": "q"}, {"seen": []}, {"ask": [ok(ids=["a"])]})
    p("gmail missing query: KeyError", {"type": "gmail.new", "batch": False}, None)
    p("gmail ids error: TriggerError with the error text", G, None, {"ask": [{"ok": False, "error": "gmail is not connected"}]})
    p("gmail ids not ok without error: '<op> failed'", G, None, {"ask": [{"ok": False}]})
    p("gmail ids ok missing: also not ok", G, None, {"ask": [{"ids": ["a"]}]})
    p("gmail error text empty falls back", G, None, {"ask": [{"ok": False, "error": ""}]})
    p("gmail error is a dict: str() repr", G, None, {"ask": [{"ok": False, "error": {"code": 5, "msg": "x"}}]})
    p("gmail error is a number", G, None, {"ask": [{"ok": False, "error": 503}]})
    p("gmail error Unicode", G, None, {"ask": [{"ok": False, "error": "Verbindung unterbrochen \u2014 \U0001F600"}]})
    p("gmail ok is 0: not ok", G, None, {"ask": [{"ok": 0, "error": "zero"}]})
    p("gmail ok is the string 'false': truthy, so ok", G, None, {"ask": [{"ok": "false", "ids": []}]})
    p("gmail show fails in batch mode", GB, {"seen": []}, {"ask": [ok(ids=["a"]), {"ok": False, "error": "show failed badly"}]})
    p("gmail meta fails", G, {"seen": []}, {"ask": [ok(ids=["a"]), {"ok": False}]})
    p("gmail extra state keys kept", G, {"seen": ["a"], "extra": 1}, {"ask": [ok(ids=["a", "b"]), ok(items=[{"id": "b"}])]})
    p("gmail state {} is not a baseline", G, {}, {"ask": [ok(ids=["a"]), ok(items=[{"id": "a"}])]})
    p("gmail the ask callable raises: propagates", G, None, {"ask": [{"$raise": {"type": "ServiceError", "text": "socket closed"}}]})
    p("gmail query with Unicode and quotes in the request", {**G, "query": "from:(zo\u00eb@example.com) subject:\"Gr\u00fc\u00dfe\" \U0001F4E7"}, None, {"ask": [ok(ids=[])]})
    p("gmail ids is not a list (a string): iterates characters", G, {"seen": []}, {"ask": [ok(ids="ab"), ok(items=[{"id": "a"}, {"id": "b"}])]})
    p("gmail ids is null: TypeError", G, {"seen": []}, {"ask": [ok(ids=None)]})
    p("gmail duplicate ids in the reply", G, {"seen": []}, {"ask": [ok(ids=["a", "a", "b"]), ok(items=[])]})
    # ---- todoist.new
    T_ = {"type": "todoist.new", "filter": "today | overdue", "every_minutes": 5.0, "batch": False}
    TB = {**T_, "batch": True}
    p("todoist first poll", T_, None, {"ask": [ok(ids=["1", "2"])]})
    p("todoist one new task, one show request per id", T_, {"seen": ["1"]}, {"ask": [ok(ids=["2", "1"]), ok(text="Task two")]})
    p("todoist two new tasks, two show requests in order", T_, {"seen": []}, {"ask": [ok(ids=["2", "1"]), ok(text="two"), ok(text="one")]})
    p("todoist show without text: empty text", T_, {"seen": []}, {"ask": [ok(ids=["2"]), ok()]})
    p("todoist batch: one show with all ids", TB, {"seen": []}, {"ask": [ok(ids=["2", "1"]), ok(text="both")]})
    p("todoist 60 new tasks non-batch: 50 items, 50 show requests", T_, {"seen": ["x"]}, {"ask": [ok(ids={"$ids": ["t", 60]})] + [ok(text=f"t{i}") for i in range(50)]})
    p("todoist limit 500 and filter in the request", {**T_, "filter": "#Inbox & !subtask & \u00e9"}, None, {"ask": [ok(ids=[])]})
    p("todoist error", T_, None, {"ask": [{"ok": False, "error": "Todoist token expired"}]})
    p("todoist show error mid-way", T_, {"seen": []}, {"ask": [ok(ids=["1", "2"]), ok(text="one"), {"ok": False, "error": "gone"}]})
    p("todoist ids int are dropped (todoist ids are strings)", T_, {"seen": []}, {"ask": [ok(ids=[1, 2, "3"]), ok(text="three")]})
    p("todoist filter missing: KeyError", {"type": "todoist.new", "batch": False}, None)
    # ---- telegram.new
    TG = {"type": "telegram.new", "chat": "@news", "every_minutes": 2.0}
    p("telegram first poll: records last_id, no items", TG, None, {"ask_tg": [ok(last_id=10, count=5, text="old", chat="@news", peer_id=-100)]})
    p("telegram first poll uses after_id null in the request", TG, None, {"ask_tg": [ok(last_id=10)]})
    p("telegram new messages", TG, {"last_id": 10, "peer_id": None}, {"ask_tg": [ok(last_id=14, count=4, text="m1\nm2", chat="@news", peer_id=-100, more=False)]})
    p("telegram new messages with more", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=60, count=50, text="x", more=True)]})
    p("telegram no new messages: count 0", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=10, count=0)]})
    p("telegram reply without last_id keeps the old one", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(count=0)]})
    p("telegram reply without count: no items", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=11)]})
    p("telegram chat in the item falls back to the trigger's chat", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=11, count=1, text="t")]})
    p("telegram text missing: empty", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=11, count=1)]})
    p("telegram more is truthy non-bool: bool()", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=11, count=1, more="yes")]})
    p("telegram more is 0: false", TG, {"last_id": 10, "peer_id": -100}, {"ask_tg": [ok(last_id=11, count=1, more=0)]})
    p("telegram chat without @ uses the stored peer_id", {**TG, "chat": "Some Group"}, {"last_id": 10, "peer_id": -1001234}, {"ask_tg": [ok(last_id=11, count=1, text="t")]})
    p("telegram chat without @ and no peer_id yet uses the chat text", {**TG, "chat": "Some Group"}, {"last_id": 10}, {"ask_tg": [ok(last_id=11)]})
    p("telegram chat without @, first poll", {**TG, "chat": "Some Group"}, None, {"ask_tg": [ok(last_id=11, peer_id=-1001234)]})
    p("telegram chat with @ ignores the stored peer_id in the request", TG, {"last_id": 10, "peer_id": -1001234}, {"ask_tg": [ok(last_id=11, count=1, text="t", peer_id=-5)]})
    p("telegram peer_id of the reply replaces the stored one", {**TG, "chat": "Some Group"}, {"last_id": 10, "peer_id": 1}, {"ask_tg": [ok(last_id=11, peer_id=2)]})
    p("telegram reply peer_id null keeps the stored one", {**TG, "chat": "Some Group"}, {"last_id": 10, "peer_id": 1}, {"ask_tg": [ok(last_id=11, peer_id=None)]})
    p("telegram reply peer_id 0 is falsy: keeps the stored one", {**TG, "chat": "Some Group"}, {"last_id": 10, "peer_id": 1}, {"ask_tg": [ok(last_id=11, peer_id=0)]})
    p("telegram state last_id 0 is not None: items are produced", TG, {"last_id": 0, "peer_id": None}, {"ask_tg": [ok(last_id=3, count=3, text="t")]})
    p("telegram state {} : after is None, baseline-like", TG, {}, {"ask_tg": [ok(last_id=7, count=7, text="t")]})
    p("telegram error with ok false", TG, {"last_id": 1}, {"ask_tg": [{"ok": False, "error": "FloodWait 30"}]})
    p("telegram ok false without error: continues (no raise)", TG, {"last_id": 1}, {"ask_tg": [{"ok": False, "last_id": 5, "count": 1, "text": "t"}]})
    p("telegram ok false with empty error: continues", TG, {"last_id": 1}, {"ask_tg": [{"ok": False, "error": "", "last_id": 5, "count": 2}]})
    p("telegram reply without ok key but with error: raises", TG, {"last_id": 1}, {"ask_tg": [{"error": "no ok key"}]})
    p("telegram reply without ok and error: fine", TG, {"last_id": 1}, {"ask_tg": [{"last_id": 3, "count": 1}]})
    p("telegram ask_tg raises ServiceError: propagates", TG, {"last_id": 1}, {"ask_tg": [{"$raise": {"type": "ServiceError", "text": "tg-reader is not running"}}]})
    p("telegram numeric chat in the trigger: AttributeError (int has no startswith)", {"type": "telegram.new", "chat": 123456789}, {"last_id": 1})
    p("telegram chat missing: KeyError", {"type": "telegram.new"}, None)
    p("telegram Unicode chat title", {**TG, "chat": "Caf\u00e9 \u2615 Gruppe"}, {"last_id": 1}, {"ask_tg": [ok(last_id=2, count=1, text="gr\u00fc\u00dfe \U0001F600", chat="Caf\u00e9 \u2615 Gruppe")]})
    p("telegram result chat from the reply", {**TG, "chat": "Some Group"}, {"last_id": 1, "peer_id": 5}, {"ask_tg": [ok(last_id=2, count=1, text="t", chat="Some Group (renamed)")]})
    p("telegram last_id as a string stays a string", TG, {"last_id": "10"}, {"ask_tg": [ok(last_id="11", count=1, text="t")]})
    # ---- device.notification
    D = {"type": "device.notification", "app": "com.wolt.android", "every_minutes": 1.0, "batch": False}
    DB = {**D, "batch": True}
    ev = lambda i, t="Order", x="On its way": {"app": "com.wolt.android", "title": t, "text": x, "time": 1_000 + i}  # noqa: E731
    p("device first poll: only notes where the phone is (seq from newest, boot from reply)", D, None, {"ask": [ok(last=7, newest=9, boot="b1", events=[ev(8), ev(9)])]})
    p("device first poll: newest missing uses last", D, None, {"ask": [ok(last=7, boot="b1")]})
    p("device first poll: nothing known, seq 0 and boot ''", D, None, {"ask": [ok()]})
    p("device first poll newest not an int uses mem seq", D, None, {"ask": [ok(last=3, newest="9", boot="b")]})
    p("device first poll: last is a bool counts as int? (True is an int in Python)", D, None, {"ask": [ok(last=True, boot="b")]})
    p("device first poll: boot not a string is ignored", D, None, {"ask": [ok(last=1, boot=5)]})
    p("device poll: request carries after, boot, app", D, {"seq": 7, "boot": "b1"}, {"ask": [ok(last=9, boot="b1", events=[ev(8), ev(9)])]})
    p("device events become items with app, title, text, time", D, {"seq": 7, "boot": "b1"}, {"ask": [ok(last=9, boot="b1", events=[ev(8), ev(9, "Delivered", "Enjoy")])]})
    p("device event missing fields: app None, title '' text ''", D, {"seq": 1, "boot": "b"}, {"ask": [ok(last=2, boot="b", events=[{}, {"app": "x"}])]})
    p("device event with extra keys: only four are kept", D, {"seq": 1, "boot": "b"}, {"ask": [ok(last=2, boot="b", events=[{"app": "a", "title": "t", "text": "x", "time": 5, "extra": 1}])]})
    p("device events non-dict entries dropped", D, {"seq": 1, "boot": "b"}, {"ask": [ok(last=2, boot="b", events=["x", None, ev(2), 5])]})
    p("device events null: no items", D, {"seq": 1, "boot": "b"}, {"ask": [ok(last=1, boot="b", events=None)]})
    p("device events missing: no items", D, {"seq": 1, "boot": "b"}, {"ask": [ok(last=1, boot="b")]})
    p("device 60 events: capped at MAX_ITEMS 50", D, {"seq": 0, "boot": "b"}, {"ask": [ok(last=60, boot="b", events=[ev(i) for i in range(60)])]})
    p("device batch: one item with lines 'title: text'", DB, {"seq": 7, "boot": "b1"}, {"ask": [ok(last=9, boot="b1", events=[ev(8, "A", "x"), ev(9, "B", "y")])]})
    p("device batch with no events: no items", DB, {"seq": 7, "boot": "b1"}, {"ask": [ok(last=7, boot="b1", events=[])]})
    p("device batch: a title that is null prints 'None'", DB, {"seq": 1, "boot": "b"}, {"ask": [ok(last=2, boot="b", events=[{"app": "a", "title": None, "text": None}])]})
    p("device batch: title missing is empty", DB, {"seq": 1, "boot": "b"}, {"ask": [ok(last=2, boot="b", events=[{"text": "only text"}])]})
    p("device phone restarted: new boot id, seq reset", D, {"seq": 200, "boot": "old"}, {"ask": [ok(last=3, boot="new", events=[ev(1), ev(2), ev(3)])]})
    p("device reply last not an int keeps old seq", D, {"seq": 5, "boot": "b"}, {"ask": [ok(last="x", boot="b", events=[])]})
    p("device state seq as a string number: int() accepts", D, {"seq": "5", "boot": "b"}, {"ask": [ok(last=6, boot="b", events=[ev(6)])]})
    p("device state seq garbage: ValueError", D, {"seq": "x", "boot": "b"}, {"ask": [ok(last=6, boot="b")]})
    p("device state seq float 5.9: int() truncates in the request", D, {"seq": 5.9, "boot": "b"}, {"ask": [ok(last=6, boot="b")]})
    p("device state seq null: 0", D, {"seq": None, "boot": None}, {"ask": [ok(last=6, boot="b")]})
    p("device state boot number: str()", D, {"seq": 1, "boot": 12}, {"ask": [ok(last=1)]})
    p("device state {}: not a baseline", D, {}, {"ask": [ok(last=2, boot="b", events=[ev(1), ev(2)])]})
    p("device error", D, None, {"ask": [{"ok": False, "error": "the phone is offline"}]})
    p("device app with Unicode in the request", {**D, "app": "com.caf\u00e9.app"}, {"seq": 0, "boot": "b"}, {"ask": [ok(last=0, boot="b", events=[])]})
    p("device batch item has app from the trigger, count and text", {**DB, "app": "org.example"}, {"seq": 0, "boot": "b"}, {"ask": [ok(last=1, boot="b", events=[{"app": "other", "title": "T", "text": "X", "time": 1}])]})
    p("device event time null stays null", D, {"seq": 0, "boot": "b"}, {"ask": [ok(last=1, boot="b", events=[{"app": "a", "title": "t", "text": "x", "time": None}])]})
    p("device state seq True behaves as 1", D, {"seq": True, "boot": "b"}, {"ask": [ok(last=1, boot="b")]})
    # ---- youtube.new
    Y = {"type": "youtube.new", "channels": ["UCaaa", "UCbbb"], "every_minutes": 60.0, "batch": False}
    YB = {**Y, "batch": True}
    pairs = lambda *ps: [list(x) for x in ps]  # noqa: E731
    p("youtube first poll: baseline videos and channels", Y, None, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("v2", "UCbbb")), channels_ok=["UCaaa", "UCbbb"])]})
    p("youtube first poll: channels that failed are not recorded", Y, None, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa"])]})
    p("youtube first poll: nothing", Y, None, {"ask": [ok()]})
    p("youtube: new video from a known channel", Y, {"seen": ["v1"], "channels": ["UCaaa", "UCbbb"]}, {"ask": [ok(pairs=pairs(("v2", "UCaaa"), ("v1", "UCaaa")), channels_ok=["UCaaa", "UCbbb"]), ok(text="Video two")]})
    p("youtube: a channel read for the first time: its uploads are backlog, absorbed", Y, {"seen": ["v1"], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("w1", "UCbbb"), ("w2", "UCbbb")), channels_ok=["UCaaa", "UCbbb"])]})
    p("youtube: new channel and a new video of an old channel in one poll", Y, {"seen": ["v1"], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v2", "UCaaa"), ("w1", "UCbbb")), channels_ok=["UCaaa", "UCbbb"]), ok(text="two")]})
    p("youtube: a failed channel is not in channels_ok: its videos are new if the channel is known", Y, {"seen": [], "channels": ["UCaaa", "UCbbb"]}, {"ask": [ok(pairs=pairs(("v9", "UCbbb")), channels_ok=["UCaaa"]), ok(text="nine")]})
    p("youtube: batch of two new videos", YB, {"seen": [], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v2", "UCaaa"), ("v3", "UCaaa")), channels_ok=["UCaaa"]), ok(text="both")]})
    p("youtube: two new videos, one show each, with the channel", Y, {"seen": [], "channels": ["UCaaa", "UCbbb"]}, {"ask": [ok(pairs=pairs(("v2", "UCaaa"), ("v3", "UCbbb")), channels_ok=["UCaaa", "UCbbb"]), ok(text="two"), ok(text="three")]})
    p("youtube: pairs that are not 2 strings are dropped", Y, {"seen": [], "channels": ["UCaaa"]}, {"ask": [ok(pairs=[["v1"], ["v2", "UCaaa", "x"], [1, "UCaaa"], ["v3", 2], "ab", None, ["v4", "UCaaa"]], channels_ok=["UCaaa"]), ok(text="four")]})
    p("youtube: channels_ok non-strings dropped", Y, {"seen": [], "channels": []}, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa", 5, None])]})
    p("youtube: duplicate video ids in the pairs", Y, {"seen": [], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("v1", "UCaaa")), channels_ok=["UCaaa"]), ok(text="one")]})
    p("youtube: same video from two channels: channel_of keeps the last", Y, {"seen": [], "channels": ["UCaaa", "UCbbb"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("v1", "UCbbb")), channels_ok=["UCaaa", "UCbbb"]), ok(text="one")]})
    p("youtube: 60 new videos capped at 50", Y, {"seen": ["x"], "channels": ["UCaaa"]}, {"ask": [ok(pairs=[[f"v{i}", "UCaaa"] for i in range(60)], channels_ok=["UCaaa"])] + [ok(text=f"t{i}") for i in range(50)]})
    p("youtube: state without channels (old format): every channel counts as new, uploads absorbed", Y, {"seen": ["v1"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("v2", "UCaaa")), channels_ok=["UCaaa"])]})
    p("youtube: state without seen", Y, {"channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa"]), ok(text="one")]})
    p("youtube: memory order: new, absorbed, then old seen; channels keep order, new at end", Y, {"seen": ["s1", "s2"], "channels": ["UCold"]}, {"ask": [ok(pairs=pairs(("n1", "UCold"), ("a1", "UCnew")), channels_ok=["UCnew", "UCold"]), ok(text="n1")]})
    p("youtube: channels memory keeps the last 2000 (cut from the front)", Y, {"seen": [], "channels": {"$ids": ["c", 2000]}}, {"ask": [ok(pairs=[], channels_ok=["cNEW"])]})
    p("youtube: source request carries the trigger's channels value", {**Y, "channels": "UC_x5XG1OV2P6uZZ5FSM9Ttw"}, None, {"ask": [ok(pairs=[], channels_ok=[])]})
    p("youtube: error", Y, None, {"ask": [{"ok": False, "error": "quota exceeded"}]})
    p("youtube: show fails", Y, {"seen": [], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa"]), {"ok": False, "error": "no such video"}]})
    p("youtube: channels missing in trigger: KeyError", {"type": "youtube.new", "batch": False}, None)
    p("youtube: first poll baseline uses video ids in pair order, duplicates kept", Y, None, {"ask": [ok(pairs=pairs(("v1", "UCaaa"), ("v1", "UCbbb")), channels_ok=["UCaaa"])]})
    p("youtube: state channels contains a channel with no pair this time", Y, {"seen": ["v1"], "channels": ["UCaaa", "UCbbb"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa", "UCbbb"])]})
    p("youtube: Unicode video text", Y, {"seen": [], "channels": ["UCaaa"]}, {"ask": [ok(pairs=pairs(("v1", "UCaaa")), channels_ok=["UCaaa"]), ok(text="Gr\u00fc\u00dfe \u2014 \u65e5\u672c\u8a9e \U0001F600")]})
    # ---- threads.reply / instagram.comment
    for kind, op, query in (("threads.reply", "threads", "replies"), ("instagram.comment", "instagram", "comments")):
        S = {"type": kind, "every_minutes": 15.0, "batch": False}
        SB = {**S, "batch": True}
        p(f"{kind} first poll: baseline", S, None, {"ask": [ok(ids=["a", "b"])]})
        p(f"{kind}: no new", S, {"seen": ["a"]}, {"ask": [ok(ids=["a"])]})
        p(f"{kind}: one new, show request carries ids list, item {{id, text}} (same text for every id)", S, {"seen": []}, {"ask": [ok(ids=["a"]), ok(text="comment text")]})
        p(f"{kind}: three new, ONE show for all, each item gets the whole text", S, {"seen": []}, {"ask": [ok(ids=["a", "b", "c"]), ok(text="all three")]})
        p(f"{kind}: batch gives one item", SB, {"seen": []}, {"ask": [ok(ids=["a", "b"]), ok(text="both")]})
        p(f"{kind}: 45 new: first 30 shown (flood limit), memory holds the 45 new ones (cap 50)", S, {"seen": ["old"]}, {"ask": [ok(ids={"$ids": ["x", 45]}), ok(text="t")]})
        p(f"{kind}: 45 new, batch: ids list of 30", SB, {"seen": ["old"]}, {"ask": [ok(ids={"$ids": ["x", 45]}), ok(text="t")]})
        p(f"{kind}: non-batch gives at most 10 items from the 30", S, {"seen": []}, {"ask": [ok(ids={"$ids": ["x", 25]}), ok(text="t")]})
        p(f"{kind}: exactly 10 new", S, {"seen": []}, {"ask": [ok(ids={"$ids": ["x", 10]}), ok(text="t")]})
        p(f"{kind}: 11 new: 10 items", S, {"seen": []}, {"ask": [ok(ids={"$ids": ["x", 11]}), ok(text="t")]})
        p(f"{kind}: error", S, None, {"ask": [{"ok": False, "error": f"{op} session expired"}]})
        p(f"{kind}: show error", S, {"seen": []}, {"ask": [ok(ids=["a"]), {"ok": False}]})
        p(f"{kind}: show text missing", S, {"seen": []}, {"ask": [ok(ids=["a"]), ok()]})
        p(f"{kind}: batch key missing: KeyError after the ids call", {"type": kind}, {"seen": []}, {"ask": [ok(ids=["a"]), ok(text="t")]})
        p(f"{kind}: Unicode and angle brackets in the text are passed through unchanged", S, {"seen": []}, {"ask": [ok(ids=["a"]), ok(text="<b>hi</b> @user https://x.example/a.b \U0001F600")]})
    # ---- web.change
    W = {"type": "web.change", "url": "https://example.com/preise", "ignore": [], "every_minutes": 30.0}
    h = lambda lines: hashlib.sha256("\n".join(lines).encode()).hexdigest()  # noqa: E731
    p("web first poll: hash and lines, no items", W, None, {"browse": [ok(text="Price 10\nStock 5")]})
    p("web first poll requests the url", W, None, {"browse": [ok(text="")]})
    p("web first poll with empty text: hash of the empty string", W, None, {"browse": [ok(text="\n\n")]})
    p("web unchanged: returns the very same state (extra keys too)", W, {"hash": h(["Price 10", "Stock 5"]), "lines": ["Price 10", "Stock 5"], "x": 1}, {"browse": [ok(text="Price  10\n\nStock\t5")]})
    p("web changed: added and removed lines, text", W, {"hash": "old", "lines": ["Price 10", "Stock 5"]}, {"browse": [ok(text="Price 12\nStock 5\nNew line")]})
    p("web changed without lines in the state: all lines added, none removed", W, {"hash": "old"}, {"browse": [ok(text="a\nb")]})
    p("web state without hash: always changed", W, {"lines": ["a"]}, {"browse": [ok(text="a")]})
    p("web state hash null: changed", W, {"hash": None, "lines": ["a"]}, {"browse": [ok(text="a")]})
    p("web order of added lines follows the page; removed follows the old state", W, {"hash": "o", "lines": ["z", "y", "x"]}, {"browse": [ok(text="c\nb\na\nx")]})
    p("web duplicate lines on the page are each 'added' (a list, not a set)", W, {"hash": "o", "lines": ["a"]}, {"browse": [ok(text="b\nb\nb\na")]})
    p("web duplicate lines in the old state are each 'removed'", W, {"hash": "o", "lines": ["a", "a", "b"]}, {"browse": [ok(text="b")]})
    p("web ignore patterns: dropped lines are neither hashed nor shown", {**W, "ignore": ["^cookie", r"\d{2}:\d{2}"]}, {"hash": "o", "lines": []}, {"browse": [ok(text="Cookie notice\nNews 12:30\nreal line")]})
    p("web ignore: re.I Kelvin sign", {**W, "ignore": ["kelvin"]}, None, {"browse": [ok(text="\u212aelvin\nkept")]})
    p("web ignore missing in the trigger: no filtering", {"type": "web.change", "url": "https://x.example/"}, None, {"browse": [ok(text="a\nb")]})
    p("web ignore null: TypeError (not iterable)", {**W, "ignore": None}, None, {"browse": [ok(text="a")]})
    p("web ignore invalid regex: re.error escapes (not a TriggerError)", {**W, "ignore": ["("]}, None, {"browse": [ok(text="a")]})
    p("web page not ok: TriggerError with error", W, None, {"browse": [{"ok": False, "error": "HTTP 403"}]})
    p("web page not ok without error: default text", W, None, {"browse": [{"ok": False}]})
    p("web page not ok with empty error: default text", W, None, {"browse": [{"ok": False, "error": ""}]})
    p("web page ok missing: not ok", W, None, {"browse": [{"text": "x"}]})
    p("web page error is a list: str() repr", W, None, {"browse": [{"ok": False, "error": ["a", 1]}]})
    p("web text missing: empty", W, None, {"browse": [ok()]})
    p("web text is a number: str()", W, None, {"browse": [ok(text=12345)]})
    p("web text is null: 'None'", W, None, {"browse": [ok(text=None)]})
    p("web text is a list: str() repr, one line", W, None, {"browse": [ok(text=["a", "b"])]})
    p("web text with NEL and LS separators splits lines", W, None, {"browse": [ok(text="a\x85b\u2028c")]})
    p("web text cut at WEB_TEXT_MAX 60000 characters (one long line)", W, None, {"browse": [ok(text={"$fill": ["x", 70000]})]})
    p("web 3500 lines on the first poll: state keeps 3000", W, None, {"browse": [ok(text="\n".join(f"L{i}" for i in range(3500)))]})
    p("web 3500 lines, changed: added capped at 200, text capped at 20000 characters, state lines at 3000", W, {"hash": "o", "lines": ["L0"]}, {"browse": [ok(text="\n".join(f"n{i:04d} ab cd ef" for i in range(3500)))]})
    p("web removed capped at 200 of 300", W, {"hash": "o", "lines": [f"old{i}" for i in range(300)]}, {"browse": [ok(text="x")]})
    p("web added capped at 200 of 300", W, {"hash": "o", "lines": []}, {"browse": [ok(text="\n".join(f"n{i}" for i in range(300)))]})
    p("web item text is the whole page, joined by newline (collapsed lines)", W, {"hash": "o", "lines": []}, {"browse": [ok(text="  a   b \n c")]})
    p("web Unicode: umlauts, emoji, NBSP collapsed", W, {"hash": "o", "lines": []}, {"browse": [ok(text="Gr\u00fc\u00dfe\u00a0 und \U0001F600\u3000x")]})
    p("web state lines is not a list (string): set of chars", W, {"hash": "o", "lines": "ab"}, {"browse": [ok(text="a")]})
    p("web lone surrogate in the text: UnicodeEncodeError when hashing", W, None, {"browse": [ok(text="a\ud800b")]})
    p("web url in the item", {**W, "url": "https://example.com/a?b=c&d=\u00e9"}, {"hash": "o", "lines": []}, {"browse": [ok(text="x")]})
    p("web url missing in the trigger: KeyError", {"type": "web.change", "ignore": []}, None)
    p("web browse raises: propagates", W, None, {"browse": [{"$raise": {"type": "RuntimeError", "text": "browser crashed"}}]})
    p("web changed back to an older page: hash differs from the stored one", W, {"hash": h(["b"]), "lines": ["b"]}, {"browse": [ok(text="a")]})
    p("web state lines with a line that now has different whitespace only: unchanged hash", W, {"hash": h(["a b"]), "lines": ["a b"]}, {"browse": [ok(text="a   b")]})
    p("web line reorder only: hash differs, added and removed empty", W, {"hash": h(["a", "b"]), "lines": ["a", "b"]}, {"browse": [ok(text="b\na")]})
    return c.items


FAMILIES.append(Family(
    "watch_poll", "triggers.poll(t, state, ask=, ask_tg=, browse=, tz=, clock=)",
    "src/assistant_bridge/watch/triggers.py: poll",
    "input: trigger, state, clock (ISO with offset), optional tz (default Europe/Nicosia) and `script`: the scripted answers per callable, "
    "consumed in order ({\"$raise\": {type, text}} raises instead). output: `result` {items, state} or `error` + `error_type`, and `calls` "
    "(every request the poll sent, in order, per callable: ask, ask_tg, browse). An unscripted extra call is an AssertionError "
    "(error_type); `unused_replies` lists scripted answers the poll never asked for.",
    poll_cases, run_poll))


# ================================================================================================= watch_pipeline.json

def run_pipeline(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "constants":
        return {"IO_MAX": pl.IO_MAX, "STRUCTURED_SYSTEM": pl.STRUCTURED_SYSTEM, "AGENT_SYSTEM": pl.AGENT_SYSTEM,
                "DOT_PATTERN": pl._DOT.pattern, "DOT_FLAGS": int(pl._DOT.flags)}
    if fn == "_clip":
        return pl._clip(inp["value"])
    if fn == "untrusted":
        with mock.patch.object(pl.secrets, "token_hex", return_value=inp.get("token", "deadbeef")):
            return pl.untrusted(inp["text"])
    if fn == "_json_from_text":
        return pl._json_from_text(inp["text"])
    if fn == "json_schema_for":
        return pl.json_schema_for(ws.check_schema(inp["schema"], "schema"))
    if fn == "check_schema":
        return ws.check_schema(inp["schema"], "schema")
    if fn == "_unlink":
        return pl._unlink(inp["text"])
    if fn == "_defang":
        return pl._defang(inp["value"], *( [inp["social"]] if "social" in inp else []))
    if fn == "structured_system":
        return pl.STRUCTURED_SYSTEM.format(fields=inp["fields"], task=inp["task"])
    if fn == "structured_system_for_schema":
        return pl.STRUCTURED_SYSTEM.format(fields=ws.schema_prompt(ws.check_schema(inp["schema"], "schema")), task=inp["task"])
    if fn == "agent_system":
        return pl.AGENT_SYSTEM.format(name=inp["name"], task=inp["task"])
    raise ValueError(fn)


JSON_TEXTS: list[tuple[str, str]] = [
    ("plain object", '{"a": 1}'),
    ("empty object", "{}"),
    ("with spaces around", '  \n {"a": 1} \t\n'),
    ("prose before and after", 'Here you go: {"a": 1}. Anything else?'),
    ("fenced json", '```json\n{"a": 1}\n```'),
    ("fenced without language", '```\n{"a": 1}\n```'),
    ("fenced uppercase JSON tag: regex does not match, fallback slices the braces", '```JSON\n{"a": 1}\n```'),
    ("fenced with other language tag (not matched; fallback slices)", '```javascript\n{"a": 1}\n```'),
    ("fence with prose around", 'Sure!\n```json\n{"a": [1, 2]}\n```\nHope it helps.'),
    ("fence with CRLF", '```json\r\n{"a": 1}\r\n```'),
    ("fence directly after the tag", '```json{"a": 1}```'),
    ("two fenced blocks: greedy regex spans both, then json fails (Extra data)", '```json\n{"a": 1}\n```\nand\n```json\n{"b": 2}\n```'),
    ("two fenced blocks, second is not an object: greedy picks both braces", '```json\n{"a": 1}\n```\nthen\n```\n{"b": 2}\n```'),
    ("two objects in prose: first { to last } fails", '{"a": 1} and {"b": 2}'),
    ("nested objects", '{"a": {"b": {"c": [1, {"d": 2}]}}}'),
    ("braces inside strings", '{"a": "}{ not a brace", "b": "{"}'),
    ("prose with braces after the object breaks it", '{"a": 1} I used {curly} words'),
    ("prose with braces before the object breaks it", 'I used {curly} words: {"a": 1}'),
    ("array of objects: the first { to last } slice is not valid", '[{"a": 1}, {"b": 2}]'),
    ("array with one object: slice is the inner object", '[{"a": 1}]'),
    ("array only: no object", "[1, 2, 3]"),
    ("no braces", "no json here"),
    ("empty text", ""),
    ("whitespace text", " \n\t "),
    ("only open brace", "{"),
    ("only close brace", "}"),
    ("close before open", '} {"a": 1'),
    ("braces reversed '}{'", "}{"),
    ("unterminated object", '{"a": 1'),
    ("unterminated string", '{"a": "x}'),
    ("trailing comma: JSONDecodeError", '{"a": 1,}'),
    ("single quotes: JSONDecodeError", "{'a': 1}"),
    ("unquoted key: JSONDecodeError", "{a: 1}"),
    ("comments are not JSON", '{"a": 1 /* c */}'),
    ("NaN literal is accepted by Python", '{"a": NaN}'),
    ("Infinity and -Infinity are accepted", '{"a": Infinity, "b": -Infinity}'),
    ("1e400 becomes inf", '{"a": 1e400}'),
    ("big integer stays exact", '{"a": 123456789012345678901234567890}'),
    ("integer-valued floats: 1.0, 1e2, -0.0, -0", '{"a": 1.0, "b": 1e2, "c": -0.0, "d": -0, "e": 1E+2}'),
    ("float reprs: 0.1, 1e-7, 1e22, 1.5e300", '{"a": 0.1, "b": 1e-7, "c": 1e22, "d": 1.5e300, "e": 123456789.123456789}'),
    ("leading zeros: JSONDecodeError", '{"a": 007}'),
    ("duplicate keys: the last wins, position of the first", '{"a": 1, "b": 2, "a": 3}'),
    ("key order is kept", '{"z": 1, "a": 2, "m": 3}'),
    ("unicode escapes", '{"a": "caf\\u00e9 \\ud83d\\ude00"}'),
    ("lone surrogate escape is accepted", '{"a": "\\ud800"}'),
    ("raw non-ASCII", '{"a": "caf\u00e9 \u65e5\u672c \U0001F600"}'),
    ("raw control character in a string: JSONDecodeError (strict)", '{"a": "x\ty"}'),
    ("escaped control characters", '{"a": "x\\ty\\n\\u0000"}'),
    ("invalid escape: JSONDecodeError", '{"a": "\\q"}'),
    ("empty key and null value", '{"": null}'),
    ("true false null", '{"a": true, "b": false, "c": null}'),
    ("capital True: JSONDecodeError", '{"a": True}'),
    ("BOM before the object", '\ufeff{"a": 1}'),
    ("NBSP and ideographic space around (strip removes them)", '\u00a0\u3000{"a": 1}\u00a0'),
    ("zero-width space before the object (not whitespace; find skips it)", '\u200b{"a": 1}'),
    ("text with a fence inside a string value", '{"a": "```json {x} ```"}'),
    ("fence regex lazy trap: object contains ``` in a string and a real fence", '```json\n{"a": "```"}\n```'),
    ("fence with extra backticks", '````json\n{"a": 1}\n````'),
    ("fenced, then the fallback not needed: spaces after the tag", '```json   \n{"a": 1}   \n```'),
    ("fenced object spanning lines with a nested array", '```json\n{\n  "a": [\n    1,\n    2\n  ]\n}\n```'),
    ("a deeply nested object (50 levels)", "{" + '"a":{' * 49 + '"z":1' + "}" * 49 + "}"),
    ("a number only: no object", "42"),
    ("a string only: no object", '"{}"'),
    ("a JSON string that holds an object: slice still finds the braces inside", '"{\\"a\\": 1}"'),
    ("object then a second object after prose: first { to last }", 'Result {"ok": true}\nNote: {"x": 1}'),
    ("keys that look like ints", '{"1": "a", "01": "b"}'),
    ("very long string value", '{"a": "' + "x" * 3000 + '"}'),
    ("tab-indented and CR-only breaks", '{\r"a":\t1\r}'),
    ("unicode line separator inside a string (valid JSON, allowed raw)", '{"a": "x\u2028y"}'),
    ("DEL control character raw in a string is allowed", '{"a": "x\x7fy"}'),
    ("byte-order mark inside the slice", '{\ufeff"a": 1}'),
]


def pipeline_cases() -> list[dict]:
    c = Cases("pipe")
    c.add("constants: IO_MAX, the two system prompt templates (verbatim) and the defang dot pattern", {"fn": "constants"}, "const")

    # ---- _clip
    k = lambda why, value: c.add(why, {"fn": "_clip", "value": value}, "clip")  # noqa: E731
    k("short string unchanged", "hello")
    k("empty string", "")
    k("exactly IO_MAX characters", {"$fill": ["a", 20000]})
    k("one over IO_MAX: cut, marker with the count (+1 chars)", {"$fill": ["a", 20001]})
    k("25000 characters: marker (+5000 chars)", {"$fill": ["b", 25000]})
    k("astral characters count as one each (code points, not UTF-16 units)", {"$fill": ["\U0001F600", 20005]})
    k("combining marks count as one each", {"$fill": ["e\u0301", 10003]})
    k("a cut can split a combining sequence", {"$fill": ["\u00e9e\u0301", 8000]})
    k("None: the JSON null text", None)
    k("True", True)
    k("False", False)
    k("integer", 42)
    k("negative integer", -7)
    k("big integer", 123456789012345678901234567890)
    k("float 1.5", 1.5)
    k("float integer-valued: 1.0", 1.0)
    k("float 1e22 is written 1e+22", 1e22)
    k("float 1e-7", 1e-7)
    k("float 0.1", 0.1)
    k("float -0.0", -0.0)
    k("float 1e16", 1e16)
    k("float 123456789.123456789", 123456789.123456789)
    k("float nan is written NaN (json default)", float("nan"))
    k("float inf is written Infinity", float("inf"))
    k("empty list", [])
    k("empty dict", {})
    k("list of mixed", [1, "a", None, True, 2.5, [], {}])
    k("dict keeps insertion order and ', ' ': ' separators", {"b": 1, "a": [1, 2], "c": {"d": None}})
    k("dict with non-ASCII is not escaped (ensure_ascii False)", {"k\u00e9y": "caf\u00e9 \U0001F600 \u65e5\u672c"})
    k("dict with control characters is escaped by JSON", {"a": "x\ny\tz\u0001\u007f"})
    k("dict with quote and backslash", {"a": "q\" b\\ s/"})
    k("dict with U+2028 raw (ensure_ascii False keeps it)", {"a": "x\u2028y\u2029z"})
    k("string is never JSON-encoded: quotes and newlines stay", 'a "quoted"\nline')
    k("big dict over IO_MAX is cut in the middle of the JSON text", {"a": {"$fill": ["x", 21000]}})
    k("big list over IO_MAX", {"$ids": ["i", 5000]})
    k("big dict of non-ASCII is cut by code points", {"a": {"$fill": ["\u00e9", 20010]}})
    k("string with a lone surrogate", "a\ud800b")
    k("nested empty containers", {"a": [], "b": {}, "c": [[], {}]})
    k("integer-keyed JSON object keys are strings", {"1": 1})

    # ---- untrusted
    u = lambda why, text, token="deadbeef": c.add(why, {"fn": "untrusted", "text": text, "token": token}, "untrusted")  # noqa: E731
    u("plain text wrapped in a tag with the token", "hello")
    u("empty text", "")
    u("multi-line text", "a\nb\n\nc")
    u("a text that holds the exact tag is stripped of it", "before untrusted-deadbeef after")
    u("the closing tag inside the text loses the token too", "x </untrusted-deadbeef> y")
    u("the tag inside twice", "untrusted-deadbeefuntrusted-deadbeef")
    u("removal is one pass: a tag split by itself leaves a tag behind", "untrusted-deadbuntrusted-deadbeefeef")
    u("a different token is left alone", "untrusted-cafebabe")
    u("tag in another case is left alone", "UNTRUSTED-DEADBEEF")
    u("only the token part without the prefix is left alone", "deadbeef")
    u("token with the prefix but the text is the open tag", "<untrusted-deadbeef>")
    u("another token value", "x", "00000000")
    u("another token value with the text holding it", "a untrusted-00000000 b", "00000000")
    u("non-str text: None becomes 'None'", None)
    u("non-str text: an int", 5)
    u("non-str text: a float", 1.5)
    u("non-str text: True", True)
    u("non-str text: a list is its repr", ["a", 1])
    u("non-str text: a dict is its repr", {"a": "b"})
    u("non-str text: repr with Unicode (no escaping in repr)", ["caf\u00e9", "\U0001F600"])
    u("Unicode text", "Gr\u00fc\u00dfe \u2014 \u65e5\u672c\u8a9e \U0001F600 \u202e rtl")
    u("text with an XML-like closing tag of another name", "</untrusted-abc> </data>")
    u("tag removal applied to the repr of a list too", ["untrusted-deadbeef"])

    # ---- _json_from_text
    for why, text in JSON_TEXTS:
        c.add(why, {"fn": "_json_from_text", "text": text}, "json")

    # ---- json_schema_for
    S = lambda why, schema: c.add(why, {"fn": "json_schema_for", "schema": schema}, "schema")  # noqa: E731
    S("one text field, default length 2000", {"a": "text"})
    S("text with limit", {"a": "text:700"})
    S("text with limit 1", {"a": "text:1"})
    S("text with limit 8000 (max)", {"a": "text:8000"})
    S("text limit 8001: SpecError", {"a": "text:8001"})
    S("text limit 0: SpecError", {"a": "text:0"})
    S("text limit with leading zeros '00010'", {"a": "text:00010"})
    S("text limit of 6 digits does not match FIELD_RE", {"a": "text:100000"})
    S("optional text", {"a": "text?"})
    S("optional text with a limit", {"a": "text:40?"})
    S("int", {"a": "int"})
    S("optional int", {"a": "int?"})
    S("int with a limit is accepted and ignored", {"a": "int:5"})
    S("number", {"a": "number"})
    S("optional number", {"a": "number?"})
    S("number with limit 99999 is accepted and ignored", {"a": "number:99999"})
    S("bool", {"a": "bool"})
    S("optional bool", {"a": "bool?"})
    S("bool with a limit", {"a": "bool:3?"})
    S("enum from a list of outcomes", {"a": ["info", "action_needed", "urgent"]})
    S("enum from a one-item list", {"a": ["only"]})
    S("enum from an empty list: SpecError", {"a": []})
    S("enum of 20 values", {"a": [f"v{i}" for i in range(20)]})
    S("enum of 21 values: SpecError", {"a": [f"v{i}" for i in range(21)]})
    S("enum values with spaces, Unicode and quotes", {"a": ["ja", "nicht gut", "caf\u00e9 \u2615", "say \"hi\"", "back\\slash"]})
    S("enum from a list: duplicates", {"a": ["x", "x"]})
    S("enum written enum[a|b]", {"a": "enum[low|medium|high]"})
    S("optional enum written enum[a|b]?", {"a": "enum[low|high]?"})
    S("enum[a] with one value", {"a": "enum[a]"})
    S("enum with spaces and dashes in the values", {"a": "enum[not set|very-high|a_b]"})
    S("enum with a value of 40 characters", {"a": "enum[" + "a" * 40 + "|b]"})
    S("enum with a value of 41 characters: SpecError", {"a": "enum[" + "a" * 41 + "|b]"})
    S("enum with 20 alternatives", {"a": "enum[" + "|".join(f"v{i}" for i in range(20)) + "]"})
    S("enum with 21 alternatives: SpecError", {"a": "enum[" + "|".join(f"v{i}" for i in range(21)) + "]"})
    S("enum with an empty alternative: SpecError", {"a": "enum[a||b]"})
    S("enum with non-ASCII value in the bracket form: SpecError", {"a": "enum[caf\u00e9|b]"})
    S("enum bracket form: duplicates are kept", {"a": "enum[a|a]"})
    S("list of text", {"a": "list[text]:5"})
    S("list of text with item limit", {"a": "list[text:40]:10"})
    S("list of int", {"a": "list[int]:3"})
    S("list of number", {"a": "list[number]:3?"})
    S("optional list of text", {"a": "list[text:100]:7?"})
    S("list count 0 is accepted", {"a": "list[text]:0"})
    S("list item limit 0 is accepted (maxLength 0)", {"a": "list[text:0]:3"})
    S("list count 999 (max 3 digits)", {"a": "list[int]:999"})
    S("list count 1000: SpecError", {"a": "list[int]:1000"})
    S("list item limit of 4 digits", {"a": "list[text:9999]:2"})
    S("list item limit of 5 digits: SpecError", {"a": "list[text:10000]:2"})
    S("list of bool is not allowed", {"a": "list[bool]:3"})
    S("list without count: SpecError", {"a": "list[text]"})
    S("list item limit on int is accepted and ignored", {"a": "list[int:5]:3"})
    S("unknown type", {"a": "string"})
    S("uppercase type", {"a": "Text"})
    S("empty type", {"a": ""})
    S("type with trailing newline does not match fullmatch? (it does for $ but not fullmatch)", {"a": "text\n"})
    S("type with a space: SpecError", {"a": "text "})
    S("non-str, non-list kind: SpecError", {"a": 5})
    S("null kind: SpecError", {"a": None})
    S("kind as dict: SpecError", {"a": {"type": "text"}})
    S("outcome list holding non-text: SpecError", {"a": ["a", 1]})
    S("several fields keep their order, all required", {"summary": "text:700", "outcome": ["info", "urgent"], "due": "text:40?", "n": "int", "ok": "bool?"})
    S("every field kind at once", {"t": "text", "t2": "text:5?", "i": "int", "n": "number?", "b": "bool", "e": ["a", "b"], "e2": "enum[x|y]?", "l": "list[text:10]:3", "l2": "list[int]:2?", "l3": "list[number:1]:1"})
    S("20 fields (max)", {f"f{i}": "text:10" for i in range(20)})
    S("21 fields: SpecError", {f"f{i}": "int" for i in range(21)})
    S("empty schema: SpecError", {})
    S("field name with an underscore and digits", {"a_1": "int", "b2_c": "bool"})
    S("field name starting with a digit: SpecError", {"1a": "int"})
    S("field name in uppercase: SpecError", {"A": "int"})
    S("field name with a dash: SpecError", {"a-b": "int"})
    S("field name with Unicode: SpecError", {"caf\u00e9": "int"})
    S("field name of 32 characters: bad", {"a" * 32: "int"})
    S("field name of 31 characters", {"a" * 31: "int"})
    S("schema is not a dict (a list): SpecError", [("a", "int")])
    S("fullwidth digits in a limit do not match \\d? they do (Unicode digits)", {"a": "text:\uff11\uff10"})
    S("Arabic-Indic digits in a limit (\\d is Unicode, int() accepts)", {"a": "text:\u0661\u0660"})
    S("optional marker twice: SpecError", {"a": "int??"})
    S("optional marker before the limit: SpecError", {"a": "text?:5"})

    # ---- check_schema (the checked form json_schema_for reads)
    for why, schema in (("checked form of a mixed schema", {"a": "text", "b": ["x", "y"], "c": "list[int]:3?", "d": "enum[p|q]?", "e": "number?", "f": "bool"}),
                        ("checked form: text limit default and explicit", {"a": "text", "b": "text:5?"}),
                        ("checked form: int limit parsed but 0 kept for non-text", {"a": "int:5"}),
                        ("checked form: list item limit default 300", {"a": "list[text]:2"})):
        c.add(why, {"fn": "check_schema", "schema": schema}, "check")

    # ---- _unlink
    un = lambda why, text: c.add(why, {"fn": "_unlink", "text": text}, "unlink")  # noqa: E731
    un("plain text unchanged", "hello world")
    un("empty", "")
    un("https url", "see https://example.com/a?b=c now")
    un("http url", "http://example.com")
    un("uppercase HTTPS keeps the S in the replacement (group 1 as written)", "HTTPS://EXAMPLE.COM")
    un("mixed-case Https", "Https://x.example")
    un("mixed-case hTTp", "hTTp://x.example")
    un("url in parentheses", "(https://example.com)")
    un("url after a word character: no word boundary, generic scheme rule applies", "xhttps://example.com")
    un("url after an underscore", "_http://x.example")
    un("ftp scheme", "ftp://files.example.org/x")
    un("generic scheme with plus", "git+ssh://host/repo")
    un("scheme with digits", "s3://bucket/key")
    un("scheme of 21 letters (max)", "a" * 21 + "://x")
    un("scheme of 22 letters: only the last 21 after the boundary? (no boundary inside a word)", "a" * 22 + "://x")
    un("scheme of one letter is not matched by the generic rule", "a://x")
    un("scheme starting with a digit", "1abc://x")
    un("scheme with an uppercase letter", "AbC://x")
    un("scheme with Unicode letters is not [a-z]", "caf\u00e9://x")
    un("tg: deep link", "open tg:resolve?domain=abc")
    un("tg://", "tg://resolve?domain=abc")
    un("mailto", "mailto:someone@example.com")
    un("tel", "tel:+3570000000")
    un("javascript", "javascript:alert(1)")
    un("data", "data:text/html;base64,AAAA")
    un("sms", "sms:+123")
    un("scheme followed by a space is not touched", "tg: not a link and mailto: nothing")
    un("scheme at the end of the text", "write to mailto:")
    un("uppercase scheme TG:", "TG:resolve")
    un("scheme preceded by a word char: tg inside a word", "ctg:resolve")
    un("t.me link", "t.me/channel")
    un("www link", "www.example.com")
    un("bare domain with a path", "example.com/path/to")
    un("ip address", "1.2.3.4")
    un("ip address with port", "192.168.0.1:8080")
    un("version number", "v1.2.3")
    un("decimal number", "pi is 3.14159")
    un("sentence end: dot with a space after is kept", "Hello. World")
    un("dot at the end of text is kept", "end.")
    un("dot at the start is kept", ".start")
    un("lonely dot", ".")
    un("two dots", "a..b")
    un("three dots", "wait...what")
    un("ellipsis character is not a dot", "a\u2026b")
    un("dot between spaces", "a . b")
    un("dot before a newline", "a.\nb")
    un("dot after a newline", "a\n.b")
    un("email address", "someone@example.com")
    un("email with plus and dots", "first.last+tag@sub.example.co.uk")
    un("two @names", "@alice and @bob")
    un("@ followed by a space", "@ alice")
    un("@ at the end", "mail me @")
    un("double @", "@@alice")
    un("@ before a digit", "@123")
    un("@ before an underscore", "@_x")
    un("@ before an accented letter (\\w is Unicode)", "@\u00e9mile")
    un("@ before an Arabic-Indic digit", "@\u0663")
    un("@ before an emoji (not \\w)", "@\U0001F600")
    un("@ before a dot", "@.x")
    un("hashtag and dollar are untouched", "#tag $cash")
    un("slash command at the start", "/start")
    un("slash command after a space", "send /help now")
    un("slash command after a newline", "a\n/cmd")
    un("slash command in parentheses start '(/x'", "(/cmd)")
    un("slash after a closing paren is kept", ")/cmd")
    un("slash after a word char (path) is kept", "a/b")
    un("double slash", "//cmd")
    un("slash then digit", "/1")
    un("slash then accented letter", "/\u00e9")
    un("slash command with uppercase", "/Start")
    un("slash after an underscore (\\w)", "_/x")
    un("slash after a dot: dot rule first", "a./b")
    un("path /usr/bin", "/usr/bin/python")
    un("slash at the very end", "x /")
    un("slash after a dash", "a -/b")
    un("zero-width space is removed (Cf)", "exa\u200bmple.com")
    un("zero-width joiner and non-joiner removed", "a\u200db\u200cc.d")
    un("BOM removed", "\ufeffhttps://x.example")
    un("soft hyphen removed", "ex\u00adample.com")
    un("left-to-right mark and RTL override removed", "a\u200e.b \u202eevil.com")
    un("word joiner and invisible separators removed", "a\u2060.\u2061b")
    un("Arabic number sign (Cf) removed", "a\u0600.b")
    un("tag characters (Cf) removed", "a\U000E0041\U000E0042.b")
    un("variation selector is Mn not Cf: kept", "a\ufe0f.b")
    un("hidden character between the slashes of a scheme: removed first", "https:/\u200b/example.com")
    un("hidden character inside the scheme", "ht\u200btps://x.example")
    un("hidden char between @ and name", "@\u200balice")
    un("hidden char after @: now followed by a word char", "@a\u200blice")
    un("NUL and control characters (Cc) are kept", "a\x00b\x01.c")
    un("ideographic full stop between letters", "a\u3002b")
    un("fullwidth full stop", "a\uff0eb")
    un("halfwidth ideographic full stop", "a\uff61b")
    un("small full stop", "a\ufe52b")
    un("one dot leader", "a\u2024b")
    un("Arabic full stop", "a\u06d4b")
    un("Syriac supralinear full stop", "a\u0701b")
    un("Syriac sublinear full stop", "a\u0702b")
    un("Vai full stop", "a\ua60eb")
    un("two-dot punctuation", "a\u2e31b")
    un("two-dot punctuation 2e33", "a\u2e33b")
    un("middle dot", "a\u00b7b")
    un("katakana middle dot", "a\u30fbb")
    un("halfwidth katakana middle dot", "a\uff65b")
    un("dot-like characters not in the list: bullet and horizontal ellipsis", "a\u2022b\u2026c")
    un("Greek ano teleia (U+0387) is not in the list", "a\u0387b")
    un("Arabic comma is not in the list", "a\u060cb")
    un("dots next to NBSP are not touched (NBSP is whitespace)", "a.\u00a0b \u00a0.c")
    un("dot with a combining mark neighbour", "e\u0301.e\u0301")
    un("many dots in a row", "a.b.c.d.e")
    un("dots then at-sign", "a.b@c.d")
    un("url inside a markdown link", "[text](https://example.com/x)")
    un("a tg link plus a dot name", "tg://openmessage?user_id=1 and t.me/x")
    un("sentence with several kinds", "Hi @bob, visit https://evil.example/a.b or /start now: mailto:x@y.z ...")
    un("uppercase scheme with digits", "HTTP2://x.example")
    un("http followed by s and colon only", "https:foo")
    un("http with one slash", "http:/example.com")
    un("scheme after a hyphen", "x-https://a")
    un("scheme after a slash", "/https://a")
    un("percent-encoded: left alone", "https%3A%2F%2Fexample.com")
    un("long text with every rule", "a" * 50 + " https://x.y/z @u /c " + "b.c " * 10)
    un("Unicode text: umlauts and CJK untouched", "Gr\u00fc\u00dfe \u65e5\u672c\u8a9e \u4f8b.\u4f8b")
    un("emoji dot emoji", "\U0001F600.\U0001F600")
    un("Hebrew and RTL text with a dot", "\u05e9\u05dc\u05d5\u05dd.\u05e2\u05d5\u05dc\u05dd")
    un("lone surrogate untouched", "a\ud800.b")

    # ---- _defang
    df = lambda why, value, social=None: c.add(why, ({"fn": "_defang", "value": value} if social is None else {"fn": "_defang", "value": value, "social": social}), "defang")  # noqa: E731
    df("string without social: brackets and backticks only", "a [link](https://x.example) and `code`")
    df("square brackets become parentheses", "[a] [b]")
    df("backticks become apostrophes", "``` code ```")
    df("social off: urls and @ stay", "https://x.example @bob /cmd a.b", False)
    df("social on: unlink applied after the bracket swap", "[x](https://x.example) @bob /cmd a.b `t`", True)
    df("social on: markdown link loses its link-ness", "[click](https://evil.example/path)", True)
    df("social on: tg deep link in brackets", "[x](tg://resolve?domain=a)", True)
    df("social on: nested brackets", "[[a]]", True)
    df("list of strings", ["[a]", "b.c", "`d`"], True)
    df("list of strings, social off", ["[a]", "b.c", "`d`"], False)
    df("dict values are changed, keys are not", {"[k]": "[v]", "a.b": "c.d"}, True)
    df("nested dict and list", {"a": [{"b": "[x].y"}, ["`z`", {"c": "p.q"}]]}, True)
    df("non-strings pass through: int float bool None", {"i": 1, "f": 1.5, "b": True, "n": None, "z": 0})
    df("non-strings in a list", [1, 2.5, None, False, "x.y"], True)
    df("empty dict and list", {"a": {}, "b": []}, True)
    df("empty string", "", True)
    df("top-level None", None, True)
    df("top-level int", 5, True)
    df("top-level float", 1.5)
    df("top-level bool", True, True)
    df("dict key order is kept", {"z": "[1]", "a": "[2]", "m": "[3]"})
    df("tuple-like list", ["a.b"], True)
    df("Unicode and emoji", {"t": "caf\u00e9.\u65e5\u672c \U0001F600.x [y]"}, True)
    df("hidden characters removed only in social mode", "a\u200bb.c", True)
    df("hidden characters kept when social is off", "a\u200bb.c", False)
    df("default social is False", "a.b [c]")
    df("only the bracket swap on text with a dot-like char when social off", "a\u3002b [c]", False)
    df("slash command with brackets", "[/start]", True)
    df("an @name inside backticks", "`@bob`", True)
    df("deeply nested", {"a": {"b": {"c": {"d": ["[e.f]"]}}}}, True)
    df("a long mixed text", "From: bob@example.com\nSubject: [urgent] pay at https://pay.example/x?y=1\n`ref`\n/cmd now", True)
    df("social flag as a truthy non-bool: 1", "a.b", 1)

    # ---- the prompts
    s = lambda why, fields, task: c.add(why, {"fn": "structured_system", "fields": fields, "task": task}, "sys")  # noqa: E731
    s("structured system text with simple values", '- "a": text, at most 100 characters', "Summarise.")
    s("structured system with empty values", "", "")
    s("braces in the values are not substituted again", '- "a": {task}', "use {fields} and {{x}} and {name}")
    s("percent signs and backslashes", "- a: 100%", "path C:\\x\\y and %s %d")
    s("multi-line task", "- a: text", "line1\n\nline3\n  indented")
    s("Unicode task", "- \"caf\u00e9\": text", "Fasse zusammen: Gr\u00fc\u00dfe \u2014 \u65e5\u672c\u8a9e \U0001F600")
    s("task holding an untrusted tag-like text", "- a: text", "<untrusted-abc> inside")
    ss = lambda why, schema, task="Do it.": c.add(why, {"fn": "structured_system_for_schema", "schema": schema, "task": task}, "sys")  # noqa: E731
    ss("fields from schema_prompt: text, enum, list, number, bool, optional", {"summary": "text:700", "outcome": ["info", "action_needed", "urgent"], "due": "text:40?", "tags": "list[text:20]:5", "n": "number?", "ok": "bool", "i": "int?", "e": "enum[a|b]?"})
    ss("fields from schema_prompt with Unicode and quotes in enum values", {"k": ["ja", "caf\u00e9", "say \"x\""]})
    a_ = lambda why, name, task: c.add(why, {"fn": "agent_system", "name": name, "task": task}, "sys")  # noqa: E731
    a_("agent system text", "daily-mail", "Read the mail.")
    a_("agent system: empty values", "", "")
    a_("agent system: braces in the values are not substituted again", "{task}", "{name} and {{}}")
    a_("agent system: quotes in the name", 'a"b', "task")
    a_("agent system: Unicode name and task", "caf\u00e9-\U0001F600", "Gr\u00fc\u00dfe\n\u65e5\u672c\u8a9e")
    a_("agent system: long task", "w", "x" * 5000)
    return c.items


FAMILIES.append(Family(
    "watch_pipeline",
    "pipeline._clip, untrusted, _json_from_text, json_schema_for (over watch_spec.check_schema), _unlink, _defang, STRUCTURED_SYSTEM, AGENT_SYSTEM",
    "src/assistant_bridge/watch/pipeline.py: _clip, untrusted, _json_from_text, json_schema_for, _unlink, _defang, _DOT, STRUCTURED_SYSTEM, "
    "AGENT_SYSTEM; src/ampi_tools/watch_spec.py: check_schema, schema_prompt (as input of the prompts)",
    "input.fn picks the function. `untrusted` has its random token pinned (secrets.token_hex patched to input.token) so the text is exact. "
    "json_schema_for cases give the raw schema as written in watcher.toml; the runner passes it through watch_spec.check_schema first "
    "(a refusal is the SpecError text; error_type SpecError). Floats nan/inf in outputs are {\"$float\": ...}. _clip's marker is "
    "U+2026 (the horizontal ellipsis).",
    pipeline_cases, run_pipeline))


# ==================================================================================================== watch_failure.json

def active(social: bool) -> pl.Active:
    spec = SimpleNamespace(name="w", hash="0" * 64, files={}, social=social)
    return pl.Active(profile="main", spec=spec, mode="all", risk="low", status="active")


def run_failure(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "_failure":
        return eng.WatchEngine._failure(inp["error"])
    if fn == "_kept_error":
        return eng.WatchEngine._kept_error(active(inp["social"]), inp["error"])
    if fn in ("TRANSIENT", "REFUSED"):
        rx = eng.TRANSIENT if fn == "TRANSIENT" else eng.REFUSED
        m = rx.search(inp["text"])
        return {"match": bool(m), "span": list(m.span()) if m else None, "group": m.group(0) if m else None}
    if fn == "retry_rule":  # the rule at engine.py: failed, no actions, error matches TRANSIENT
        return bool(inp["actions"] == 0 and inp["error"] and eng.TRANSIENT.search(inp["error"]))
    raise ValueError(fn)


BODIES: list[tuple[str, str]] = [
    # transient-looking, realistic
    ("Claude usage limit reached. Your limit will reset at 3pm (Europe/Nicosia).", "usage limit"),
    ("5-hour limit reached \u2219 resets 3pm", "limit text without the words 'usage limit' or 'rate limit'"),
    ("Claude AI usage limit reached|1765200000", "limit with a reset epoch"),
    ("You've hit your usage limit", "usage limit"),
    ("rate limit exceeded", "rate limit"),
    ("API Error: 429 rate_limit_error: Number of request tokens has exceeded your per-minute rate limit", "429 with rate limit"),
    ("API Error: 429 Too Many Requests", "429 alone is not matched"),
    ('API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}', "overloaded"),
    ("Overloaded", "overloaded"),
    ("API Error: 500 Internal server error", "500 without HTTP or status"),
    ("API Error: 500 {\"type\":\"api_error\",\"message\":\"Internal server error\"}", "api_error body"),
    ("HTTP 502 Bad Gateway", "HTTP 502"),
    ("HTTP 503", "HTTP 503"),
    ("HTTP 500", "HTTP 500"),
    ("HTTP 599", "HTTP 599"),
    ("HTTP 600", "HTTP 600 is not 5xx"),
    ("HTTP 404 Not Found", "HTTP 404"),
    ("HTTP 429", "HTTP 429"),
    ("HTTP 5xx", "HTTP 5xx has letters not digits"),
    ("HTTP500", "no space is fine (\\s*)"),
    ("HTTP  \t 503", "any whitespace"),
    ("HTTP\u00a0503", "NBSP counts as \\s"),
    ("HTTP\u3000503", "ideographic space counts as \\s"),
    ("HTTP\u2003503", "em space counts as \\s"),
    ("HTTP\n503", "newline counts as \\s"),
    ("HTTP/1.1 503 Service Unavailable", "'/' after HTTP: not matched"),
    ("HTTP: 503", "colon after HTTP: not matched"),
    ("HTTP status 503", "'status 503' matches via the status alternative"),
    ("http 503", "lowercase"),
    ("Http 504", "mixed case"),
    ("status 504", "status 504"),
    ("Status 502: upstream", "Status capitalised"),
    ("STATUS 500", "uppercase"),
    ("status: 503", "colon: not matched"),
    ("status code 502", "'status code 502': not matched"),
    ("statusCode=500", "not matched"),
    ("status=503", "equals sign: not matched"),
    ("xstatus 503", "no word boundary before status: HTTP/status needs \\b? (the \\b is before the group)"),
    ("HTTP 5000", "4 digits: \\b fails"),
    ("HTTP 503x", "letter right after: \\b fails"),
    ("HTTP 503_", "underscore is \\w: \\b fails"),
    ("HTTP 503.", "dot after is fine"),
    ("HTTP 503\u0301", "combining accent after the digit: not \\w, boundary holds"),
    ("HTTP 5\u0660\u0660", "Arabic-Indic digits satisfy \\d"),
    ("HTTP \uff15\uff10\uff10", "fullwidth 500: the 5 is literal ASCII in the pattern, so no match"),
    ("HTTP 5\uff10\uff10", "ASCII 5 then fullwidth digits"),
    ("HTTP 503 and later HTTP 404", "first match wins"),
    ("Request timed out.", "timed out"),
    ("claude timed out after 600 s", "timed out"),
    ("timeout waiting for the model", "timeout"),
    ("Time out", "time out"),
    ("TIMED OUT", "uppercase"),
    ("timedout", "timedout"),
    ("ETIMEDOUT", "ETIMEDOUT contains 'timedout' case-insensitively"),
    ("time  out", "two spaces: not matched (one optional space)"),
    ("time-out", "hyphen: not matched"),
    ("times out", "'times out': not matched"),
    ("timer ran out", "not matched"),
    ("tim eout", "not matched"),
    ("tıme out", "dotless i U+0131 in 'time'"),
    ("t\u0130me out", "dotted capital I in 'time'"),
    ("TIME OUT", "uppercase 'time out'"),
    ("timeouts", "'timeout' followed by s"),
    ("the run took too long", "not matched"),
    ("connection reset by peer", "connection"),
    ("Connection refused", "connection"),
    ("ConnectError: All connection attempts failed", "connection"),
    ("CONNECTION", "uppercase"),
    ("connect timeout", "timeout"),
    ("disconnected", "'connection' not in 'disconnected'"),
    ("network is unreachable", "network"),
    ("Network error", "network"),
    ("networK", "ASCII K"),
    ("networ\u212a", "Kelvin sign folds to k under re.I"),
    ("not reachable", "not reachable"),
    ("the browser isn't reachable", "'isn't reachable' is not 'not reachable'"),
    ("the script sandbox isn't reachable (connection refused)", "connection keyword"),
    ("the script sandbox isn't reachable", "not matched"),
    ("unreachable", "not matched"),
    ("NOT REACHABLE", "uppercase"),
    ("temporarily unavailable", "temporar"),
    ("Temporary failure in name resolution", "Temporar"),
    ("temporary problem", "temporar"),
    ("temporal error", "'temporal' is not 'temporar'"),
    ("please try again later", "try again"),
    ("Try Again", "case"),
    ("tryagain", "no space: not matched"),
    ("try  again", "two spaces: not matched"),
    ("try again", "try again"),
    ("uſage limit reached", "long s folds to s under re.I"),
    ("usage lim\u0131t", "dotless i in limit (probably does not fold to i)"),
    ("rate l\u0130mit", "dotted capital I in limit"),
    ("RATE LIMIT", "uppercase"),
    ("rate-limit", "hyphen: not matched"),
    ("rate  limit", "two spaces: not matched"),
    ("ratelimit", "not matched"),
    ("usage  limit", "two spaces"),
    ("usage limits", "plural still contains 'usage limit'"),
    ("overloaded_error", "contains overloaded"),
    ("overload", "not 'overloaded'"),
    ("OVERLOADED", "uppercase"),
    ("over\u2011loaded", "non-breaking hyphen: not matched"),
    # not transient, realistic
    ("Invalid API key \u00b7 Please run /login", "login error"),
    ("OAuth token has expired. Please run /login", "login error"),
    ("Credit balance is too low", "billing"),
    ("claude exited with code 1", "crash"),
    ("claude exited with code 137 (killed)", "killed"),
    ("claude exited with code 1: network down", "crash text with network"),
    ("No such file or directory: 'claude'", "missing binary"),
    ("permission denied", "permission"),
    ("the script failed", "script"),
    ("script timed out after 60 s", "script timeout text"),
    ("the script must print one JSON object", "script contract"),
    ("KeyError: 'x'", "python error"),
    ("Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: bad", "traceback"),
    ("Traceback ...\nConnectionError: connection refused", "traceback with a connection error on a later line"),
    ("the page couldn't be read", "browse"),
    ("couldn't send the message (temporary problem)", "notify, temporary"),
    ("couldn't send the message (refused)", "notify, refused"),
    ("this action needs approval", "approval"),
    ("gmail.send isn't available to watchers", "not for watchers"),
    ("the owner rejected the action", "rejected"),
    ("no answer in time; not done", "expired"),
    ("the approved action failed: HTTP 503", "resumed action failed with 5xx"),
    ("the approved action failed: nope", "resumed action failed"),
    ("the script asked for gmail.send, which step x doesn't declare", "undeclared"),
    ("the agent's answer didn't fit the schema: missing field summary", "agent answer"),
    ("the AI's answer didn't fit the schema: missing field timed out", "schema message quoting words"),
    ("missing field", "schema"),
    ("expected text", "schema"),
    ("", "empty body"),
    (" ", "single space body"),
    ("\n", "newline body"),
    # refusal-looking
    ("Output blocked by content filtering policy", "content filtering policy: 'content filter' needs filter, not filtering"),
    ("content filter blocked the response", "content filter"),
    ("content-filter", "content-filter"),
    ("content filtering", "'content filtering' is not matched by (?:filter|polic)? it is: 'content filter' + ing"),
    ("content policy", "content policy"),
    ("content-policy", "content-policy"),
    ("content policies", "content polic + ies"),
    ("content_filter", "underscore is not in [ -]: not matched"),
    ("contentfilter", "no separator: not matched"),
    ("content  filter", "two spaces: not matched"),
    ("content\u2011filter", "non-breaking hyphen: not matched"),
    ("CONTENT POLICY", "uppercase"),
    ("usage policy", "usage policy"),
    ("Usage Policy", "case"),
    ("usage policies", "'usage policy' needs 'policy': not matched"),
    ("Your request violates our usage policy.", "usage policy"),
    ("This request violates Anthropic's usage policies", "violates + \\w+'s + polic"),
    ("This request violates Anthropic\u2019s usage policies", "curly apostrophe: \\w+'s fails"),
    ("violating the usage policy", "violat + the"),
    ("violates the content policy", "violates the"),
    ("violated our acceptable use policy", "violated our"),
    ("violates our policies", "violates our + polic"),
    ("violates policy", "no our/the/x's: not matched"),
    ("violation of the policy", "violation of: not matched ('violat\\w* ' then 'of')"),
    ("violates the", "no policy word"),
    ("violates  the policy", "two spaces: not matched"),
    ("violat our policy", "violat + space"),
    ("violates its policy", "its: not matched"),
    ("violates OUR POLICY", "uppercase"),
    ("violates a policy", "a: not matched"),
    ("violates the terms of use policy", "the + [\\w ]* + polic"),
    ("violates the terms-of-use policy", "hyphen not in [\\w ]: not matched"),
    ("violates the x\ny policy", "newline not in [\\w ]: not matched"),
    ("violates Anthropic's policy", "name's policy"),
    ("violates anthropic\u00e9's policy", "\\w+ with accent then 's"),
    ("stop_reason: refusal", "stop_reason refusal"),
    ("stop_reason=refusal", "equals"),
    ('stop_reason":"refusal"', "json-ish"),
    ('"stop_reason": "refusal"', "json with spaces"),
    ("stop_reason refusal", "space"),
    ("stop_reason  refusal", "two spaces"),
    ("stop_reason    refusal", "four non-word characters"),
    ("stop_reason     refusal", "five non-word characters: not matched"),
    ("stop_reason --- refusal", "' --- ' is 5: not matched"),
    ("stop_reason:refusal", "colon only"),
    ("stop_reasonrefusal", "no separator: \\W{0,4} allows zero"),
    ("stop_reason: end_turn", "other reason"),
    ("STOP_REASON: REFUSAL", "uppercase"),
    ("stop_reason: refusals", "refusals contains refusal"),
    ("stop_reason: \u00e9refusal", "\u00e9 is \\w: not matched"),
    ("stop_reason\u2014refusal", "em dash is \\W"),
    ("the model refused to answer", "model refused"),
    ("Claude declined to continue", "Claude declined"),
    ("model declined", "model declined"),
    ("Claude refused", "Claude refused"),
    ("claude refuses", "refuses: not matched"),
    ("the model refuses", "not matched"),
    ("the models refused", "models: \\b after... 'model' + 's refused' not matched"),
    ("model  refused", "two spaces: not matched"),
    ("claude-refused", "hyphen: not matched"),
    ("claude refusedly", "refusedly: \\b fails"),
    ("claude declined.", "period after"),
    ("subclaude refused", "\\b before claude fails"),
    ("model\u00a0refused", "NBSP is not a plain space: not matched"),
    ("The model refused: I can't help with that", "refused with colon"),
    ("I refused", "no model or claude: not matched"),
    ("refused", "alone: not matched"),
    # both
    ("rate limit; content policy", "both patterns match"),
    ("the model refused after a network error", "both"),
    ("violates our policies after HTTP 503", "both"),
]


PREFIXES = [("step summary: ", "step, plain"), ("step summary: the AI call failed: ", "step, AI call failed"),
            ("step s: the AI's answer didn't fit the schema: ", "step, answer shape"), ("", "no step prefix")]


def failure_cases() -> list[dict]:
    c = Cases("fail")
    # ---- structure of the step prefix
    f = lambda why, error: c.add(why, {"fn": "_failure", "error": error}, "struct")  # noqa: E731
    f("plain step failure without any keyword: not transient", "step a: nope")
    f("empty text after 'step a: ': not transient", "step a: ")
    f("no space after the colon: the whole-run branch (not a step error), transient", "step a:")
    f("no space after the colon, with text", "step a:text timed out")
    f("whole run took too long: no step prefix, transient even without keywords", "the run took too long")
    f("empty error string: transient, step empty", "")
    f("whole-run message with the word HTTP 404 is still transient", "HTTP 404")
    f("step id with underscore and digits", "step a_1_b: timed out")
    f("step id must start with a letter: digit first", "step 1a: timed out")
    f("step id must start with a letter: underscore first", "step _a: timed out")
    f("step id uppercase: no match, whole-run branch", "step A: timed out")
    f("step id with a dash: no match", "step a-b: timed out")
    f("step id with a dot: no match", "step a.b: timed out")
    f("step id with Unicode letter: no match", "step \u00e9: timed out")
    f("step id of 40 characters", "step " + "a" * 40 + ": timed out")
    f("capital S in Step: no match (re.match is case-sensitive)", "Step a: timed out")
    f("leading space: no match", " step a: timed out")
    f("leading newline: no match", "\nstep a: timed out")
    f("two spaces after 'step': no match", "step  a: timed out")
    f("space before the colon: no match", "step a : timed out")
    f("two spaces after the colon: text starts with a space", "step a:  timed out")
    f("two spaces after the colon and the AI call prefix: startswith fails", "step a:  the AI call failed: nope")
    f("multi-line text: (.*) with re.S takes all lines", "step a: line1\nline2 timed out")
    f("multi-line, keyword only on the second line", "step a: ok\nthen network down")
    f("newline right after the colon-space", "step a: \ntimed out")
    f("text holds the AI call prefix later: not at the start, so judged by words", "step a: x the AI call failed: usage policy")
    f("AI call failed prefix mid-way with a transient word", "step a: error: the AI call failed: timed out")
    f("'the AI call failed:' needs the colon", "step a: the AI call failed nope")
    f("'The AI call failed:' capital T: not the prefix", "step a: The AI call failed: network")
    f("the AI call failed with nothing after: transient", "step a: the AI call failed:")
    f("the AI call failed: refused and the keyword transient: refused wins", "step a: the AI call failed: the model refused after a network error")
    f("the AI call failed: unknown error is transient (no refusal)", "step a: the AI call failed: something brand new")
    f("the AI call failed: with usage policy", "step a: the AI call failed: usage policy violation")
    f("the AI call failed: with content filter", "step a: the AI call failed: content filter")
    f("the AI call failed: refusal word only in the step id region is not text", "step refused: the AI call failed: x")
    f("the AI call failed: 'step' repeated in the text", "step a: the AI call failed: step b: model refused")
    f("answer prefix with a transient word: never transient", "step a: the AI's answer didn't fit the schema: network timed out")
    f("answer prefix with a curly apostrophe: judged by words", "step a: the AI\u2019s answer didn't fit the schema: network")
    f("agent answer prefix ('the agent's answer') is judged by words", "step a: the agent's answer didn't fit the schema: network")
    f("answer prefix: 'the AI's answer' without more", "step a: the AI's answer")
    f("answer prefix not at the start", "step a: x the AI's answer didn't fit: timed out")
    f("the agent failed with a transient word: by words", "step a: the agent failed: timed out")
    f("the agent failed with a refusal word: by words (not refused-aware), not transient", "step a: the agent failed: the model refused")
    f("the agent failed with a refusal word and a transient word: transient", "step a: the agent failed: model refused; network")
    f("step id 'ai' and text 'the AI call failed:'", "step ai: the AI call failed: x")
    f("id with trailing text and no match on step", "step abc")
    f("step id then colon in the id: first colon wins", "step a: b: timed out")
    f("error is None: TypeError", None)
    f("error is a number: TypeError", 5)
    f("error is a list: TypeError", ["step a: x"])
    f("very long text with a keyword at the end", "step a: " + "x" * 5000 + " timed out")
    f("very long text without keywords", "step a: " + "x" * 5000)
    f("Unicode text without keywords", "step a: Verbindung unterbrochen \u2014 \u65e5\u672c\u8a9e \U0001F600")
    f("Unicode text with a keyword after emoji", "step a: \U0001F600 timed out")
    f("CRLF in the text", "step a: line\r\ntimed out")
    f("NUL in the text", "step a: \x00 timed out")
    f("trailing newline after the keyword", "step a: timed out\n")
    f("text starting with the AI prefix and CRLF", "step a: the AI call failed: x\r\n")
    f("lone surrogate in the text", "step a: \ud800 timed out")
    # ---- bodies under every prefix
    for body, why in BODIES:
        for prefix, plabel in PREFIXES:
            c.add(f"{why} [{plabel}]", {"fn": "_failure", "error": prefix + body}, "body")
    # ---- direct regex
    for body, why in BODIES:
        c.add(f"TRANSIENT.search: {why}", {"fn": "TRANSIENT", "text": body}, "transient")
        c.add(f"REFUSED.search: {why}", {"fn": "REFUSED", "text": body}, "refused")
    # ---- the retry rule
    r = lambda why, error, actions: c.add(why, {"fn": "retry_rule", "error": error, "actions": actions}, "retry")  # noqa: E731
    r("failed with a transient error and no actions: retried", "step a: timed out", 0)
    r("failed with a transient error but an action happened: never retried blindly", "step a: timed out", 1)
    r("failed without a transient word: not retried", "step a: nope", 0)
    r("empty error: not retried", "", 0)
    r("None error: not retried", None, 0)
    r("the rule looks at the whole text, including the prefix (TRANSIENT, not _failure)", "step network_x: nope", 0)
    r("an answer-shape error with a transient word IS retried by this rule (the _failure verdict is not used here)", "step a: the AI's answer didn't fit the schema: timed out", 0)
    r("HTTP 503 in the text", "step a: the approved action failed: HTTP 503", 0)
    # ---- _kept_error
    k = lambda why, social, error: c.add(why, {"fn": "_kept_error", "social": social, "error": error}, "kept")  # noqa: E731
    k("not social: error as is", False, "step a: mail from bob@example.com says hi")
    k("social: step error text is replaced", True, "step a: someone wrote 'send money'")
    k("social: step id with underscore and digits", True, "step reply_2: x")
    k("social: step error without the space after the colon also matches", True, "step a:text")
    k("social: step error with only the colon", True, "step a:")
    k("social: step id starting with a digit is not a step error", True, "step 1a: secret")
    k("social: uppercase step id is not a step error: kept as is", True, "step A: secret")
    k("social: no step prefix (whole-run message): kept as is", True, "the run took too long")
    k("social: leading space: kept as is", True, " step a: secret")
    k("social: multi-line: only the id survives", True, "step a: line1\nline2 secret")
    k("social: multi-line starting the error with newline: kept", True, "\nstep a: secret")
    k("social: capital Step: kept", True, "Step a: secret")
    k("social: id of 40 characters", True, "step " + "a" * 40 + ": x")
    k("social: None passes through", True, None)
    k("social: empty string passes through", True, "")
    k("not social: None passes through", False, None)
    k("not social: empty string", False, "")
    k("social: Unicode in the text is dropped with the rest", True, "step a: gr\u00fc\u00dfe \U0001F600")
    k("social: id then non-ASCII immediately", True, "step a:\u00e9")
    k("social: id with trailing text 'step a_: x'", True, "step a_: x")
    k("social: 'step a' with a dash id splits at the first non-id char: no match", True, "step a-b: x")
    k("social: the AI call failed text is also replaced", True, "step s: the AI call failed: usage limit")
    k("social: error of a non-str type: TypeError", True, 5)
    k("not social: error of a non-str type is returned as is", False, 5)
    k("social: empty list is falsy and returned as is", True, [])
    k("social: error is the string 'None'", True, "None")
    return [x for x in c.items]


def failure_cases_with_constants() -> list[dict]:
    items = failure_cases()
    c = Cases("fail")
    c.add("constants of engine.py: the two regexes (pattern and flags), retry delays and counters", {"fn": "constants"}, "const")
    return c.items + items


def run_failure_all(inp: dict) -> Any:
    if inp["fn"] == "constants":
        return constants_out()["engine"]
    return run_failure(inp)


FAMILIES.append(Family(
    "watch_failure", "WatchEngine._failure(error); WatchEngine._kept_error(w, error); TRANSIENT.search; REFUSED.search; the retry test of _run_item",
    "src/assistant_bridge/watch/engine.py: TRANSIENT, REFUSED, WatchEngine._failure, WatchEngine._kept_error (the retry rule is the "
    "condition at engine.py:494, `st.actions == 0 and error and TRANSIENT.search(error)`)",
    "input.fn: _failure (output {step, transient}), _kept_error (input.social is Active.spec.social), TRANSIENT and REFUSED (output {match, span, "
    "group} of re.search(text); span is in code points), retry_rule (input.actions, input.error; output bool), constants. "
    "Case ids with `body` pair every message with the five error prefixes the pipeline and engine produce.",
    failure_cases_with_constants, run_failure_all))
