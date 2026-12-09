"""Stage 2b decode vectors (decode_*.json): today's bot code reproduces every stored case.

A failure means bot.py changed something the Rust `channel-telegram::decode` and the bot logic have to match, or this Python
formats something differently from 3.12.3 (the generator's). Same rule as test_vectors.py: no version skips. Python-internal
exception texts and the date range of `datetime.fromtimestamp` are compared exactly on 3.12 only.
"""

from __future__ import annotations

import json
import sys

import decode_vectors as dv
import pytest
import vectorlib

FAMILIES = {f.name: f for f in dv.FAMILIES}
HERE = vectorlib.HERE
IS_312 = sys.version_info[:2] == (3, 12)


def load(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))


def test_every_family_has_a_file_and_no_stray_files():
    stored = {p.stem for p in HERE.glob("decode_*.json")}
    assert stored == set(FAMILIES), f"files {sorted(stored ^ set(FAMILIES))} do not match decode_vectors.py: regenerate on 3.12.3"


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_header_and_inputs(name):
    fam = FAMILIES[name]
    doc = load(name)
    assert doc["python"] == "3.12.3"
    assert doc["generator"] == dv.GENERATOR
    assert doc["function"] == fam.function
    assert doc["source"] == fam.source
    assert doc.get("note", "") == fam.note
    for k, v in fam.header.items():
        assert doc[k] == v, f"header {k} is stale"
    assert doc["cases"], "no cases"
    for case in doc["cases"]:
        assert "input" in case and ("output" in case) != ("error" in case)
        assert ("error_type" in case) == ("error" in case)
    stored = [c["input"] for c in doc["cases"]]
    assert stored == [vectorlib.jsonable(i) for i in fam.inputs], f"{name}.json is stale: regenerate on 3.12.3"


def _date_range_case(name: str, case: dict) -> bool:
    """fromtimestamp outside the common range raises, and with which exception differs by platform and version."""
    if name == "decode_message_time":
        d = case["input"]["msg"].get("date")
        return isinstance(d, int) and not isinstance(d, bool) and not 0 <= d <= 253402300799
    return False


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_cases_reproduce(name):
    fam = FAMILIES[name]
    bad = []
    for i, case in enumerate(load(name)["cases"]):
        got = dv.compute(fam.run, case["input"])
        want = case
        if not IS_312:
            if _date_range_case(name, case):
                continue
            if "error_type" in want:  # (the class stays, the text may differ)
                want = {**want, "error": got.get("error")}
        if got != want:
            bad.append((i, str(case["input"])[:160], want.get("output", want.get("error")), got.get("output", got.get("error"))))
    assert not bad, f"{len(bad)} of {len(load(name)['cases'])} cases differ; first: {bad[0]}"


# ---------------------------------------------------------------------------------------------------- pins on the vectors

def test_scrub_wire_forms_load_to_the_same_message():
    for case in load("decode_scrub")["cases"]:
        for message, raw in zip(case["input"]["messages"], case["input"]["wire"]):
            assert json.loads(raw) == message
            assert "\\/" in raw or "/" not in json.dumps(message)  # (escaped like Telegram's servers)


def test_scrub_replaces_the_key_and_keeps_the_length():
    key = dv.KEY
    seen = 0
    for case in load("decode_scrub")["cases"]:
        (m,) = case["input"]["messages"]
        (events,) = case["output"]["results"]
        if not events or "process" not in events[0]:
            continue
        out = events[0]["process"]["messages"][0]
        if dv.bot_mod.DASH_KEY.search(json.dumps(m)):
            seen += 1
            assert key not in json.dumps(out), case["input"]["note"]
        else:
            assert out == m, case["input"]["note"]  # (a text that is not a key stays as it is)
        assert len(json.dumps(out)) == len(json.dumps(m)), case["input"]["note"]  # (entities stay in place)
    assert seen >= 15


def test_tagged_by_reply_agrees_with_the_reply_facts():
    """The `reply` block of decode_facts mirrors inline expressions of bot.py; for messages without entities `tagged` is a pure
    function of it, so the mirror cannot drift from `_tagged` unnoticed."""
    n = 0
    for case in load("decode_facts")["cases"]:
        m, out = case["input"]["msg"], case["output"]
        if m.get("entities") or m.get("caption_entities") or not isinstance(out["tagged"], bool):
            continue
        r = out["reply"]
        expected = "forward_origin" not in m and bool(r and r["from_bot"] and not r["is_thread_root"])
        assert out["tagged"] is expected, case["input"]["note"]
        n += 1
    assert n >= 20


def test_constants_the_rust_port_must_carry():
    from assistant_bridge import bot
    assert bot.MAX_DOWNLOAD_BYTES == 20 * 1024 * 1024 and bot.DEVICE_QUIET == 20.0 and bot.PROTECT_SECONDS == 3.0
    assert bot.DASH_KEY.pattern == r"([#?&])k=[A-Za-z0-9_-]{43}"
    assert load("decode_scrub")["dash_key"] == bot.DASH_KEY.pattern
    assert load("decode_quiet")["device_quiet_seconds"] == bot.DEVICE_QUIET
    assert load("decode_attachments")["max_download_bytes"] == bot.MAX_DOWNLOAD_BYTES


def test_the_gif_saves_two_files():
    """The decode trap of 19.3: a GIF is `animation` and `document` and Python saves both, document first."""
    case = next(c for c in load("decode_attachments")["cases"] if c["input"]["note"].startswith("a GIF: Telegram sends both"))
    assert len(case["output"]["notes"]) == 2
    assert [e[0] for e in case["output"]["events"]] == ["get_file", "download_file", "get_file", "download_file"]
    assert case["output"]["notes"][0].endswith("(file)") and case["output"]["notes"][1].endswith("(animation)")
