"""Regenerates the stage 2e-A1 vectors: tests/vectors/watch_triggers.json, watch_time.json, watch_poll.json,
watch_pipeline.json and watch_failure.json, from today's code. Refuses to run on anything but Python 3.12.3 (the server's).

    uv run --python 3.12.3 python tests/vectors/gen_watch_engine_vectors.py

(Needs IANA tzdata: the dev dependency `tzdata` or the system's.) Existing vector files are written by the other generators;
this one never touches them. See README.md for the WSL command.
"""

from __future__ import annotations

import sys

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"gen_watch_engine_vectors.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
             "vectors are generated only by the server's Python")

import watch_engine_vectors as wev  # noqa: E402
from vectorlib import HERE  # noqa: E402


def main() -> None:
    for fam in wev.FAMILIES:
        doc = wev.doc_of(fam)
        ids = [c["id"] for c in doc["cases"]]
        assert len(ids) == len(set(ids)), f"{fam.name}: duplicate case ids"
        text = wev.dumps_doc(doc)
        (HERE / f"{fam.name}.json").write_text(text, encoding="utf-8", newline="\n")
        errors = sum(1 for c in doc["cases"] if "error" in c)
        print(f"{fam.name}.json: {len(doc['cases'])} cases ({errors} raise), {len(text) // 1024} KiB")


if __name__ == "__main__":
    main()
