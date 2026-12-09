#!/usr/bin/env python3
"""Regex pre-flight (stage 2e, Q4): do the live watchers' patterns behave the same in the Rust port?

The only regular expressions a watcher holds are the `ignore` patterns of its `web.change` triggers, searched with
re.I in every (whitespace-collapsed) line of the page (watch/triggers.py:_filter_lines). This script reads the
approved watchers from ampi-tools' database (read-only), runs every pattern through Python's `re` and through the
Rust `PyRegex` (the `preflight` example of crates/pytext), on a test corpus with Unicode case traps plus lines built
from the pattern's own letters, and compares the spans.

It prints watcher names, pattern numbers and same/different, never a pattern or a line: the patterns are the
owner's. Also prints the time zones the watcher engine uses.

usage: regex-preflight.py PREFLIGHT_BINARY [WATCH_DB] [BRIDGE_CONFIG]
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import subprocess
import sys
import tomllib

WATCH_DB = "/home/ampitools/watch.sqlite3"
CONFIG = "/home/assistant/config.toml"

CORPUS = [
    "Price: €12.99 — SALE 50% OFF today only!",
    "Updated 2026-12-08 14:00 UTC (last checked 3 min ago)",
    "Цена: 1 200 ₽ · Скидка 10% · В НАЛИЧИИ",
    "ΣΊΣΥΦΟΣ σίσυφος ς Σ σ — Ελληνικά",
    "İstanbul ıi Iı İi DİYARBAKIR",
    "Straße STRASSE strasse ß ẞ",
    "ﬁle ﬂow ﬀ office",
    "K k K Kelvin Å å Å ſ s S",
    "ǅ ǆ Ǆ ǈ ǉ Ǉ",
    "Ω ω Ω µ μ Μ",
    "１２３ ４５６ ²³ Ⅻ ⅻ ① 𝟘𝟙",
    "שלום עולם مرحبا بالعالم",
    "😀 emoji 👍🏽 ok ✓ ✔",
    "visitors: 12,345 · views 6.7k · likes 89",
    "Cookie banner: Accept all / Reject all",
    "Ad · Sponsored · Advertisement",
    "Copyright © 2026 Example Ltd. All rights reserved.",
    "session=abc123DEF456; csrf=Zz9_-",
    "a" * 300,
    "",
    "tab\tand  double  spaces",
    "line with trailing dot.",
    "MiXeD CaSe WoRdS 123abc ABC123",
]

TRAPS = str.maketrans({"i": "İ", "I": "ı", "s": "ſ", "k": "K", "S": "ẞ"})


def norm(line: str) -> str:
    return " ".join(line.split())


def derived(pattern: str) -> list[str]:
    """Lines built from the pattern's literal letters, in several cases, alone and inside text."""
    sample = {"d": "7", "w": "a", "s": " ", "D": "x", "W": "-", "S": "x"}
    lit = re.sub(r"\\([A-Za-z])", lambda m: sample.get(m.group(1), " "), pattern)
    lit = re.sub(r"[\\^$.|?*+()\[\]{}]", " ", lit)
    lit = " ".join(lit.split())
    if not lit:
        return []
    out = []
    for v in (lit, lit.upper(), lit.lower(), lit.swapcase(), lit.casefold(), lit.translate(TRAPS)):
        out += [v, f"Before {v} after", f"{v}{v}", f"x{v}9"]
    return out


def ignore_patterns(db_path: str) -> list[tuple[str, int, str]]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = db.execute(
        "SELECT w.profile, w.name, w.status, s.files FROM watchers w JOIN snapshots s ON s.hash = w.hash "
        "WHERE w.status IN ('active', 'paused', 'failing') ORDER BY w.profile, w.name").fetchall()
    found = []
    print(f"approved watchers: {len(rows)}")
    for profile, name, status, files in rows:
        raw = tomllib.loads(base64.b64decode(json.loads(files)["watcher.toml"]).decode("utf-8"))
        kinds = [t.get("type") for t in raw.get("triggers", [])]
        n = 0
        for t in raw.get("triggers", []):
            if t.get("type") == "web.change":
                for p in t.get("ignore", []):
                    n += 1
                    found.append((f"{profile}/{name}", n, p))
        print(f"  {profile}/{name} ({status}): triggers {', '.join(map(str, kinds))}; ignore patterns: {n}")
    return found


def python_spans(p: str, lines: list[str]) -> list[str] | str:
    try:
        r = re.compile(p, re.I)
    except re.error:
        return "ERR"
    return [f"{m.start()}:{m.end()}" if (m := r.search(t)) else "-" for t in lines]


def main() -> int:
    binary = sys.argv[1]
    db = sys.argv[2] if len(sys.argv) > 2 else WATCH_DB
    config = sys.argv[3] if len(sys.argv) > 3 else CONFIG
    pats = ignore_patterns(db)
    differ = 0
    for where, n, p in pats:
        lines = [norm(x) for x in CORPUS + derived(p)]
        stdin = "1\n" + p.encode().hex() + "\n" + "".join(t.encode().hex() + "\n" for t in lines)
        rust = subprocess.run([binary], input=stdin, capture_output=True, text=True, check=True).stdout.split("\n")[0]
        py = python_spans(p, lines)
        if py == "ERR" or rust.startswith("ERR"):
            same = py == "ERR" and rust.startswith("ERR")
            detail = f"compile: python {'error' if py == 'ERR' else 'ok'}, rust {rust if rust.startswith('ERR') else 'ok'}"
        else:
            r = rust.split(" ")
            bad = [i for i, (a, b) in enumerate(zip(py, r)) if a != b]
            same = not bad and len(py) == len(r)
            detail = f"{len(lines)} lines, {len(bad)} differ" + (f" (line kinds: {sorted({'corpus' if i < len(CORPUS) else 'derived' for i in bad})})" if bad else "")
        differ += not same
        print(f"  {where} pattern {n}: {'SAME' if same else 'DIFFERENT'} ({detail})")
    print(f"patterns: {len(pats)}, different: {differ}")
    try:
        with open(config, "rb") as f:
            cfg = tomllib.load(f)
        zones = sorted({str(p.get("timezone", "UTC")) for p in cfg.get("profiles", [])})
        print(f"time zones in the config (profiles' timezone): {', '.join(zones)}")
    except OSError as e:
        print(f"config not read: {e}")
    print("(the engine prefers the home time zone from personal info; see the bridge log line 'timezone from personal info')")
    return 1 if differ else 0


if __name__ == "__main__":
    sys.exit(main())
