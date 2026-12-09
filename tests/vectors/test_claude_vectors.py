"""Stage 2c group B vectors (claude_*.json): today's claude_runner.py and bot.py reproduce every stored case.

A failure means the Python changed something the Rust runner has to match (argv, environment, retry, parse, the browse rules), or this
Python formats something differently from 3.12.3 (the generator's). Same rule as the other vector tests: no version skips, except the
Python-internal exception texts (compared on 3.12 only).
"""

from __future__ import annotations

import json
import sys

import claude_vectors as cv
import decode_vectors as dv
import pytest
import vectorlib

FAMILIES = {f.name: f for f in cv.FAMILIES}
HERE = vectorlib.HERE
IS_312 = sys.version_info[:2] == (3, 12)


def load(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))


def test_every_family_has_a_file_and_no_stray_files():
    stored = {p.stem for p in HERE.glob("claude_*.json")}
    assert stored == set(FAMILIES), f"files {sorted(stored ^ set(FAMILIES))} do not match claude_vectors.py: regenerate on 3.12.3"


def test_the_existing_golden_file_is_not_this_generators():
    assert not (HERE / "bridge_claude_args.json").name.startswith("claude_")  # (kept apart: gen_vectors.py owns it)


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_header_and_inputs(name):
    fam = FAMILIES[name]
    doc = load(name)
    assert doc["python"] == "3.12.3"
    assert doc["generator"] == cv.GENERATOR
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


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_cases_reproduce(name):
    fam = FAMILIES[name]
    bad = []
    for i, case in enumerate(load(name)["cases"]):
        got = dv.compute(fam.run, case["input"])
        want = case
        if not IS_312 and "error_type" in want:  # (the class stays, the text may differ)
            want = {**want, "error": got.get("error")}
        if got != want:
            bad.append((i, str(case["input"])[:160], want.get("output", want.get("error")), got.get("output", got.get("error"))))
    assert not bad, f"{len(bad)} of {len(load(name)['cases'])} cases differ; first: {bad[0]}"


# ---------------------------------------------------------------------------------------------------- pins on the vectors

MINIMUMS = {"claude_argv": 30, "claude_run_turn": 30, "claude_browse_rule": 100, "claude_social": 10, "claude_thread_id": 20,
            "claude_clean_env": 10, "claude_parse_output": 30, "claude_scope_tools": 25, "claude_mcp_setup": 10}


@pytest.mark.parametrize("name,n", sorted(MINIMUMS.items()))
def test_enough_cases(name, n):
    assert len(load(name)["cases"]) >= n


def test_the_only_crash_is_a_lone_surrogate_name():
    crashes = [(n, c["input"], c["error_type"]) for n in FAMILIES for c in load(n)["cases"] if "error" in c]
    assert [(n, t) for n, _i, t in crashes] == [("claude_thread_id", "UnicodeEncodeError")], crashes


def test_every_argv_starts_the_same_way_and_ends_with_the_extra_args():
    for case in load("claude_argv")["cases"]:
        i, argv = case["input"], case["output"]["argv"]
        n = len(i["command"])
        assert argv[:n] == i["command"] and argv[n:n + 4] == ["-p", "--output-format", "json", "--strict-mcp-config"]
        extra = i.get("extra_args", [])
        assert argv[len(argv) - len(extra):] == extra
        flag = "--resume" if i["resume"] else "--session-id"
        assert argv[argv.index(flag) + 1] == i["session_id"]
        assert ("--resume" in argv) != ("--session-id" in argv)


def test_the_retry_changes_only_the_session_flag():
    n = 0
    for case in load("claude_run_turn")["cases"]:
        spawns = [e[1] for e in case["output"]["events"] if e[0] == "spawn"]
        if len(spawns) < 2:
            continue
        a, b = (s["argv"] for s in spawns)
        a = [x for x in a if x not in ("--resume", "--session-id")]
        b = [x for x in b if x not in ("--resume", "--session-id")]
        assert a == b and spawns[0]["env"] == spawns[1]["env"] and spawns[0]["cwd"] == spawns[1]["cwd"]
        stdins = [e[1] for e in case["output"]["events"] if e[0] == "stdin"]
        assert len(set(stdins)) == 1
        n += 1
    assert n >= 8


def test_a_run_never_gets_the_billing_variables_unless_the_runner_was_given_them():
    """clean_env is applied by main.py before ClaudeRunner is built; the runner's own default does it for os.environ."""
    case = next(c for c in load("claude_run_turn")["cases"] if c["input"]["env"] is None)
    (spawn,) = [e[1] for e in case["output"]["events"] if e[0] == "spawn"]
    assert "ANTHROPIC_API_KEY" not in spawn["env"] and "ANTHROPIC_AUTH_TOKEN" not in spawn["env"]
    assert spawn["env"]["MAIN_BOT_TOKEN"] == "123:x"  # (the bot tokens are the caller's business: main.py passes their names)


def test_the_social_argv_carries_its_server_text_verbatim():
    for case in load("claude_social")["cases"]:
        out = case["output"]
        assert out["argv"][out["argv"].index("--mcp-config") + 1] == out["extra_args"][1]
        assert out["argv"][out["argv"].index("--tools") + 1] == "" and out["argv"][out["argv"].index("--setting-sources") + 1] == ""
        denied = out["argv"][out["argv"].index("--disallowedTools") + 1].split(",")
        assert denied[-len(cv.bot_mod.SOCIAL_DENIED):] == list(cv.bot_mod.SOCIAL_DENIED)
        assert "--permission-prompt-tool" not in out["argv"]


def test_constants_the_rust_port_must_carry():
    (case,) = load("claude_constants")["cases"]
    out = case["output"]
    assert out["SOCIAL_ORIGIN"] == "forwarded:social" and out["STOP_TERM_WAIT_SECONDS"] == 10
    assert out["MISSING_SESSION_PATTERN"] == ["no conversation found", True] and out["SESSION_IN_USE_PATTERN"] == ["already in use", True]
    assert len(out["COMMAND_RUNNERS"]) == 36 and "env" in out["COMMAND_RUNNERS"]
    assert out["DENIED_TOOLS"][-1] == "mcp__ampi__approve"
