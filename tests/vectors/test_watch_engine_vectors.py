"""Stage 2e-A1: today's code reproduces every stored case of watch_triggers / watch_time / watch_poll / watch_pipeline /
watch_failure (.json), so the vectors can never drift from Python (the oracle for the Rust port of 2e-B1).

A failure means the Python changed a value the Rust port has to match, or this Python formats something differently from 3.12.3
(the generator's). No version skips for the values. Python-internal exception texts (TypeError, JSONDecodeError, ...) are exact on
3.12 only; elsewhere the exception class is compared.
"""

from __future__ import annotations

import json
import sys

import pytest
import watch_engine_vectors as wev
from vectorlib import HERE

FAMILIES = {f.name: f for f in wev.FAMILIES}
IS_312 = sys.version_info[:2] == (3, 12)


def load(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))


def _loose(case: dict) -> dict:
    if IS_312 or "error" not in case:
        return case
    return {**case, "error": ""}


def test_every_family_has_a_file():
    for name in FAMILIES:
        assert (HERE / f"{name}.json").exists(), f"{name}.json is missing: regenerate on 3.12.3"


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_header_and_inputs(name):
    fam = FAMILIES[name]
    doc = load(name)
    assert doc["python"] == "3.12.3"
    assert doc["generator"] == wev.GENERATOR
    assert doc["function"] == fam.function
    assert doc["source"] == fam.source
    assert doc["note"] == fam.note
    assert doc["cases"], "no cases"
    ids = [c["id"] for c in doc["cases"]]
    assert len(ids) == len(set(ids))
    for case in doc["cases"]:
        assert set(case) in ({"id", "why", "input", "output"}, {"id", "why", "input", "error", "error_type"}), case["id"]
        assert case["why"]
    stored = [{k: c[k] for k in ("id", "why", "input")} for c in doc["cases"]]
    assert stored == fam.cases(), f"{name}.json is stale: regenerate on 3.12.3"


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_cases_reproduce(name):
    fam = FAMILIES[name]
    bad = []
    for c in load(name)["cases"]:
        expected = _loose({k: v for k, v in c.items() if k not in ("id", "why", "input")})
        got = _loose(wev.compute(fam.run, c["input"]))
        if got != expected:
            bad.append((c["id"], c["why"], str(expected)[:300], str(got)[:300]))
    assert not bad, f"{len(bad)} cases differ; first: {bad[0]}"


def test_the_pinned_numbers():
    """What the note of section 7.3 item 5 and the engine rely on (a change here is a change of behaviour)."""
    c = load("watch_triggers")["cases"][0]["output"]
    assert c["triggers"] == {"SEEN_MAX": 2000, "MAX_ITEMS": 50, "GMAIL_PER_POLL": 20, "REGEX_TIMEOUT": 10,
                             "LATE_LIMIT_SECONDS": 10800.0, "WEB_TEXT_MAX": 60000}
    assert c["pipeline"]["IO_MAX"] == 20000
    assert c["engine"]["RETRY_DELAYS"] == [60, 300, 1800]


def test_dst_cases_cover_every_zone_and_both_changes():
    cases = load("watch_time")["cases"]
    for tz in ("Europe/Nicosia", "Europe/Athens", "Europe/Berlin", "America/New_York", "Australia/Adelaide"):
        key = tz.split("/")[1].lower()
        gap = [c for c in cases if c["id"].startswith(f"time-dst-{key}-") and "gap (clocks forward)" in c["why"]]
        overlap = [c for c in cases if c["id"].startswith(f"time-dst-{key}-") and "overlap (clocks back)" in c["why"]]
        assert gap and overlap, tz
    assert [c for c in cases if c["id"].startswith("time-dst-kolkata-")]
    assert not [c for c in cases if c["id"].startswith("time-dst-kolkata-") and "gap" in c["why"].split(":")[0]]
    assert [c for c in cases if "INSTANT ARITHMETIC WOULD" in c["why"]], "no case shows the wall-clock quirk"


def test_poll_covers_every_trigger_kind():
    kinds = {c["input"]["trigger"].get("type") for c in load("watch_poll")["cases"]}
    assert kinds >= {"gmail.new", "todoist.new", "telegram.new", "youtube.new", "threads.reply", "instagram.comment", "web.change",
                     "device.notification", "time.every", "time.at", "manual"}
    for c in load("watch_poll")["cases"]:
        if "output" in c:  # a script left over means the case does not ask what it was meant to
            assert "unused_replies" not in c["output"] or "error" in c["output"], c["id"]
            assert not c["output"].get("error", "").startswith("unscripted"), c["id"]
