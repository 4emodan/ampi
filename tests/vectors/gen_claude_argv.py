"""Regenerates the stage 2c group B vectors: tests/vectors/claude_*.json, from today's claude_runner.py and bot.py. Refuses to run on
anything but Python 3.12.3 (the server's).

    uv run --python 3.12.3 python tests/vectors/gen_claude_argv.py

(Run it from the repository root with PYTHONPATH=tests/vectors if you use a venv directly. The other vector files are written by
gen_vectors.py, gen_watch_spec_vectors.py and gen_decode.py; this one never touches them, in particular not bridge_claude_args.json.)
"""

from __future__ import annotations

import sys

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"gen_claude_argv.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
             "vectors are generated only by the server's Python")

import claude_vectors as cv  # noqa: E402
import decode_vectors as dv  # noqa: E402
from vectorlib import HERE  # noqa: E402


def main() -> None:
    for fam in cv.FAMILIES:
        doc = cv.family_doc(fam)
        (HERE / f"{fam.name}.json").write_text(dv.dumps_family(doc), encoding="utf-8", newline="\n")
        crashes = sum(1 for c in doc["cases"] if "error" in c)
        print(f"{fam.name}.json: {len(doc['cases'])} cases ({crashes} crash{'es' if crashes != 1 else ''} of today's code)")


if __name__ == "__main__":
    main()
