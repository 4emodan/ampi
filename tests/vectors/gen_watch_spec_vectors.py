"""Regenerates the stage 2a vectors: tests/vectors/watch_spec_*.json, py_regex_probes.json, py_regex_inventory.json and
py_unicode_tables.json, from today's code. Refuses to run on anything but Python 3.12.3 (the server's).

    uv run --python 3.12.3 python tests/vectors/gen_watch_spec_vectors.py

(Existing vector files are written by gen_vectors.py; this one never touches them.) See README.md for the WSL command.
"""

from __future__ import annotations

import sys

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"gen_watch_spec_vectors.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
             "vectors are generated only by the server's Python")

import watch_spec_vectors as wv  # noqa: E402
from vectorlib import HERE  # noqa: E402


def write(name: str, text: str) -> None:
    (HERE / f"{name}.json").write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    for fam in wv.FAMILIES:
        doc = wv.family_doc(fam)
        write(fam.name, wv.dumps_family(doc))
        errors = sum(1 for c in doc["cases"] if "error" in c)
        print(f"{fam.name}.json: {len(doc['cases'])} cases ({errors} errors)")
    inv = wv.inventory_doc()
    write("py_regex_inventory", wv.dumps_inventory(inv))
    print(f"py_regex_inventory.json: {len(inv['patterns'])} calls in {len(inv['files'])} files")
    uni = wv.unicode_tables()
    write("py_unicode_tables", wv.dumps_unicode(uni))
    print(f"py_unicode_tables.json: unidata {uni['unidata_version']}, {len(uni['tables'])} tables")


if __name__ == "__main__":
    main()
