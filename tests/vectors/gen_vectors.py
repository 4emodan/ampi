"""Regenerates every vector file in tests/vectors/ from today's code.

Refuses to run on anything but Python 3.12.3 (the server's): the vectors are the reference a Rust port must
reproduce, and some outputs (tomllib messages, float and string formatting) can differ between versions.

    uv run --python 3.12.3 python tests/vectors/gen_vectors.py

See README.md for the exact WSL command.
"""

from __future__ import annotations

import json
import sys

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"gen_vectors.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
             "vectors are generated only by the server's Python")

import vectorlib  # noqa: E402
from vectorlib import GENERATOR, HERE, PYTHON, RUN_ID_REGEX, jsonable  # noqa: E402


def write(name: str, doc: dict) -> None:
    text = json.dumps(doc, indent=1, ensure_ascii=True) + "\n"
    (HERE / f"{name}.json").write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    for v in vectorlib.VECTORS:
        cases = []
        for inp in v.inputs:
            inp = jsonable(inp)
            cases.append({"input": inp, "output": jsonable(v.run(inp))})
        doc: dict = {"python": PYTHON, "generator": GENERATOR, "function": v.function, "source": v.source}
        if v.note:
            doc["note"] = v.note
        if v.name == "idem_keys":
            doc["run_id_regex"] = RUN_ID_REGEX
        doc["cases"] = cases
        write(v.name, doc)
        print(f"{v.name}.json: {len(cases)} cases")
    import json_columns
    json_columns.write()
    import schemas
    schemas.write_all()


if __name__ == "__main__":
    main()
