"""Writes tests/cases/datetime_eq.json: `a == b` of TOML date and time values, as Python 3.12 answers it.

Run with the Python 3.12 the vectors are made with (`python gen_python_datetime_eq.py`). Each entry is
[type of a, isoformat of a, type of b, isoformat of b, a == b].
"""

import json
import pathlib
from datetime import date, datetime, time, timedelta, timezone

HERE = pathlib.Path(__file__).parent


def tz(hours, minutes=0):
    return timezone(timedelta(hours=hours, minutes=minutes))


VALUES = [
    datetime(1979, 5, 27, 7, 32, 0),
    datetime(1979, 5, 27, 7, 32, 0, 500000),
    datetime(1979, 5, 27, 7, 32, 0, tzinfo=timezone.utc),
    datetime(1979, 5, 27, 8, 32, 0, tzinfo=tz(1)),
    datetime(1979, 5, 27, 7, 32, 0, tzinfo=tz(1)),
    datetime(1979, 5, 27, 0, 32, 0, tzinfo=tz(-7)),
    datetime(1979, 5, 27, 7, 32, 0, 500000, tzinfo=timezone.utc),
    datetime(1979, 5, 27, 0, 0, 0),
    date(1979, 5, 27),
    time(7, 32),
    datetime(1, 1, 1, 0, 0, 0, tzinfo=tz(5, 30)),
    datetime(2024, 2, 29, 23, 59, 59, tzinfo=timezone.utc),
    datetime(2024, 3, 1, 0, 0, 0, tzinfo=tz(1)),
    datetime(1969, 12, 31, 23, 0, 0, tzinfo=tz(-1)),
]

out = []
for i, a in enumerate(VALUES):
    for b in VALUES[i:]:
        out.append([type(a).__name__, a.isoformat(), type(b).__name__, b.isoformat(), a == b])
(HERE / "cases" / "datetime_eq.json").write_text(json.dumps(out, indent=0) + "\n", encoding="utf-8")
