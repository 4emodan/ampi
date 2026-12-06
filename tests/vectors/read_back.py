"""Opens sample databases with today's Python code and checks that everything in manifest.json reads back.

    python tests/vectors/read_back.py DIR

Checks, for DIR written by make_sample_dbs.py (or handed back by a Rust stage that added rows and manifest entries):
- every `checks` item reads back through the Python APIs with the expected value;
- the raw text of every JSON column equals the manifest's text (R1: not the parsed value, the bytes);
- `volatile` values (clock and random values) are unchanged, and ISO timestamps keep the bridge format.
Exit code 0 when all hold; the problems are printed otherwise.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import make_sample_dbs as m


def check(folder: Path | str) -> list[str]:
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    problems: list[str] = []
    for f in manifest["files"]:
        if not (folder / f).exists():
            problems.append(f"missing database {f}")
    if problems:
        return problems

    got = m.readers(folder)
    for name, expected in manifest["checks"].items():
        if got.get(name) != expected:
            problems.append(f"read back differs: {name}: expected {expected!r}, got {got.get(name)!r}")
    extra = sorted(set(got) - set(manifest["checks"]))
    if extra:
        problems.append(f"readers() returns items the manifest does not list: {extra}")

    # JSON columns: raw text, compared as the keyed rows the manifest lists (a Rust stage may add rows: those are checked
    # only if it listed them; a listed row that is gone or changed is a problem)
    now = {(x["db"], x["table"], x["column"], json.dumps(x["key"], sort_keys=True)): x["value"]
           for x in m.column_values(folder, m.JSON_COLUMNS)}
    for x in manifest["json_raw"]:
        k = (x["db"], x["table"], x["column"], json.dumps(x["key"], sort_keys=True))
        if k not in now:
            problems.append(f"JSON row gone: {k}")
        elif now[k] != x["value"]:
            problems.append(f"JSON text differs: {k}: expected {x['value']!r}, got {now[k]!r}")

    vol = {(x["db"], x["table"], x["column"], json.dumps(x["key"], sort_keys=True)): x["value"]
           for x in m.column_values(folder, m.VOLATILE)}
    iso = re.compile(manifest["iso_regex"])
    for x in manifest["volatile"]:
        k = (x["db"], x["table"], x["column"], json.dumps(x["key"], sort_keys=True))
        if k not in vol:
            problems.append(f"volatile row gone: {k}")
            continue
        if vol[k] != x["value"]:
            problems.append(f"volatile value changed: {k}: {x['value']!r} -> {vol[k]!r}")
        if x["db"] == "bridge" and x["column"] in m.ISO_COLUMNS and vol[k] is not None and not iso.match(str(vol[k])):
            problems.append(f"not an ISO timestamp (YYYY-MM-DDTHH:MM:SS+00:00): {k}: {vol[k]!r}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    problems = check(argv[1])
    for p in problems:
        print("PROBLEM:", p)
    print("read back: ok" if not problems else f"read back: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
