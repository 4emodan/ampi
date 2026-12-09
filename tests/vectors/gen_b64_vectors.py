"""Regenerates tests/vectors/watch_b64.json: what Python 3.12.3's base64.b64decode(s) and base64.b64decode(s, validate=True)
return or raise for many strings. Refuses to run on anything but Python 3.12.3 (the server's).

    uv run --python 3.12.3 python tests/vectors/gen_b64_vectors.py

Each case is [input, lenient, strict]; a result is ["ok", hex of the bytes] or ["err", class name, text].
"""

from __future__ import annotations

import base64
import itertools
import json
import random
import sys
from pathlib import Path

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"gen_b64_vectors.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
             "vectors are generated only by the server's Python")


def result(fn, s: str) -> list:
    try:
        return ["ok", fn(s).hex()]
    except Exception as e:  # noqa: BLE001 - the class and text are the data
        return ["err", type(e).__name__, str(e)]


def main() -> None:
    cases: list[str] = ["", "=", "==", "===", "====", "A", "AA", "AAA", "AAAA", "AAAA=", "AAAA==", "AAA=", "AAA==", "AA==", "AA=",
                        "AA=A", "AA==A", "Az/==", "Az/=", "QQ==", "QQ=", "QQ", "Q", "QUJD", "QUJDRA==", "QUJDRA=", "QUJDRA", "QUJDR",
                        "=QUJD", "QU=JD", "QUJD\n", "QU\nJD", " QUJD ", "QUJD\r\n", "QQ==\n", "QQ==\nQQ==", "QQ==QQ==", "QQ======",
                        "QQ= =", "QQ=\n=", "Q=Q=", "QUJDQ", "QUJDQ=", "QUJDQ==", "QUJDQ===", "QUJDQUJDQ", "A" * 5, "A" * 9, "A" * 13,
                        "café", "QUJDé", "é", "QQ==é", "€€€€", "QUJD\U0001f600", "\x00",
                        "QUJD\x00", "QU-JD_", "-_-_", "QUJD====", "QUJDRA===", "AAAAAAAA==", "AAAAAAA=", "AAAAAAA==", "AAAAAA=",
                        "AAAAAA==", "AAAAAA===", "AAAAAA=A", "A===", "A=", "A==", "AA=\n=", "AA\n==", "!AAA", "AAA!", "AA!A", "A!AAA"]
    for n in range(0, 6):
        cases += ["".join(t) for t in itertools.product("AQ/=!\n", repeat=n)]
    rng = random.Random(20251209)
    for _ in range(4000):
        n = rng.randint(6, 12)
        cases.append("".join(rng.choice("AAQQz/=== \n!") for _ in range(n)))
    for n in range(0, 20):
        raw = bytes(rng.randrange(256) for _ in range(n))
        enc = base64.b64encode(raw).decode()
        cases += [enc, enc + "=", enc + "==", enc + "\n", enc + "A", enc[:-1] if enc else enc]
    seen: set[str] = set()
    out = []
    for s in cases:
        if s in seen:
            continue
        seen.add(s)
        out.append([s, result(base64.b64decode, s), result(lambda t: base64.b64decode(t, validate=True), s)])
    path = Path(__file__).resolve().parent / "watch_b64.json"
    path.write_text(json.dumps({"python": sys.version.split()[0], "cases": out}, ensure_ascii=True, separators=(",", ":")) + "\n",
                    encoding="utf-8", newline="\n")
    print(f"{path.name}: {len(out)} cases")


if __name__ == "__main__":
    main()
