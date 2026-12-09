"""Stage 2a vectors (watch_spec_*.json, py_regex_*.json, py_unicode_tables.json): today's code reproduces every stored case.

A failure means the Python changed a value the Rust `watch-spec` crate has to match, or this Python formats something
differently from 3.12.3 (the generator's). Same rule as test_vectors.py: no version skips for the case files. The only
skip is the Unicode tables, which are a property of the Unicode database of the running Python (unidata_version): they
are compared when that version equals the stored one and skipped with the reason otherwise (Windows uses a newer Python).
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata

import pytest
import vectorlib
import watch_spec_vectors as wv

FAMILIES = {f.name: f for f in wv.FAMILIES}
HERE = vectorlib.HERE


def load(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))


def test_every_family_has_a_file_and_no_stray_files():
    stored = {p.stem for p in HERE.glob("watch_spec_*.json")} | {p.stem for p in HERE.glob("py_regex_probes.json")}
    expected = set(FAMILIES)
    assert stored == expected, f"files {sorted(stored ^ expected)} do not match the families in watch_spec_vectors.py: regenerate on 3.12.3"
    for name in ("py_regex_inventory", "py_unicode_tables"):
        assert (HERE / f"{name}.json").exists()


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_header_and_inputs(name):
    fam = FAMILIES[name]
    doc = load(name)
    assert doc["python"] == "3.12.3"
    assert doc["generator"] == wv.GENERATOR
    assert doc["function"] == fam.function
    assert doc["source"] == fam.source
    assert doc.get("note", "") == fam.note
    for k, v in fam.header.items():
        assert doc[k] == v, f"header {k} is stale"
    assert doc["cases"], "no cases"
    for case in doc["cases"]:
        assert "input" in case and ("output" in case) != ("error" in case)
        if "error_type" in case:
            assert "error" in case
    stored = [c["input"] for c in doc["cases"]]
    assert stored == [vectorlib.jsonable(i) for i in fam.inputs], f"{name}.json is stale: regenerate on 3.12.3"


IS_312 = sys.version_info[:2] == (3, 12)


def _toml11() -> bool:
    import tomllib
    try:
        tomllib.loads("a = {b = 1,}")
        return True
    except tomllib.TOMLDecodeError:
        return False


def _is_toml10_only(case: dict) -> bool:
    n = case["input"].get("note", "") if isinstance(case["input"], dict) else ""
    return n.startswith("TOML 1.0 only")


def _loose(case: dict) -> dict:
    """Python-internal message texts (TypeError, JSONDecodeError) differ between Python versions: compared exactly on 3.12 only."""
    if IS_312:
        return case
    case = dict(case)
    if "error_type" in case:
        case["error"] = ""
    out = case.get("output")
    if isinstance(out, dict) and ("value_error" in out or "loads_error" in out):
        case["output"] = {k: v for k, v in out.items() if k != "message"}
    return case


@pytest.mark.parametrize("name", sorted(FAMILIES))
def test_cases_reproduce(name):
    fam = FAMILIES[name]
    bad = []
    for i, case in enumerate(load(name)["cases"]):
        if _is_toml10_only(case) and _toml11():
            continue  # this Python's tomllib speaks TOML 1.1 (3.15+); the server's 3.12.3 speaks 1.0
        got = _loose(wv.compute(fam.run, case["input"]))
        case = _loose(case)
        if got != case:
            bad.append((i, str(case["input"])[:300], {k: v for k, v in case.items() if k != "input"}, {k: v for k, v in got.items() if k != "input"}))
    assert not bad, f"{len(bad)} of {len(load(name)['cases'])} cases differ; first: {bad[0]}"


def test_spec_errors_are_spec_errors():
    """Only a SpecError text is a refusal; any other error_type is a crash the port may have to reproduce or avoid."""
    crashes = {}
    for name in FAMILIES:
        for c in load(name)["cases"]:
            if "error_type" in c:
                crashes.setdefault(name, set()).add(c["error_type"])
    assert set(crashes) <= {"watch_spec_check_path", "watch_spec_trigger_identity", "watch_spec_render", "watch_spec_risk", "watch_spec_condition",
                            "watch_spec_snapshot_hash", "watch_spec_output", "watch_spec_parse", "watch_spec_manifest"}, crashes


def test_inventory_is_current():
    stored = json.loads((HERE / "py_regex_inventory.json").read_text(encoding="utf-8"))
    assert stored == vectorlib.jsonable(wv.inventory_doc()), "py_regex_inventory.json is stale: regenerate on 3.12.3"


def test_inventory_holds_what_the_task_names():
    inv = load("py_regex_inventory")
    pats = {(e["file"], e["pattern"]) for e in inv["patterns"]}
    assert ("src/ampi_tools/watch_spec.py", r"^[a-z0-9][a-z0-9_-]{0,39}$") in pats
    assert any(e["file"] == "src/assistant_bridge/watch/engine.py" and e["assigned_to"] == "TRANSIENT" for e in inv["patterns"])
    assert not inv["from_re_imports"], "someone wrote `from re import ...`: the inventory only sees re.<function>"
    assert {e["method"] for e in inv["patterns"]} >= {"compile", "match", "search", "fullmatch", "sub", "split"}


def test_unicode_tables_current():
    stored = json.loads((HERE / "py_unicode_tables.json").read_text(encoding="utf-8"))
    assert stored["python"] == "3.12.3" and stored["generator"] == wv.GENERATOR
    if stored["unidata_version"] != unicodedata.unidata_version:
        pytest.skip(f"the Unicode tables are those of unidata {stored['unidata_version']} (Python 3.12.3); this Python "
                    f"{sys.version.split()[0]} has {unicodedata.unidata_version}, and re, str and unicodedata answer from that database")
    got = vectorlib.jsonable(wv.unicode_tables())
    for k in ("function", "source", "note"):
        assert stored[k] == got[k]
    for k in ("tables", "lower_special", "lower_to_ascii", "ignorecase_ascii"):
        assert stored[k] == got[k], f"{k} differ from this Python's Unicode data"


def test_unicode_tables_stable_facts():
    """Facts that hold in every Unicode version the project can meet (so they run on Windows too)."""
    t = load("py_unicode_tables")["tables"]

    def has(table, cp):
        return any(a <= cp <= b for a, b in t[table])
    assert has("re_s", 0x1c) and has("re_s", 0xa0) and has("re_s", 0x2028) and has("re_s", 0x3000) and not has("re_s", 0x200b)
    assert has("re_d", 0x663) and has("re_d", 0xff15) and not has("re_d", 0xb2)
    assert has("str_strip_default", 0x85) and has("str_splitlines_break", 0x85) and not has("str_splitlines_break", 0xa0)
    assert has("category_Cf", 0x200b) and has("category_Cf", 0x202e) and has("category_Cc", 0x7f) and has("category_Zl", 0x2028) and has("category_Zp", 0x2029)
    assert has("category_Mn", 0x301) and has("category_Me", 0x20dd) and has("category_Zs", 0x3000)
    assert wv.ws.HIDDEN_RE.search(" ") is None and wv.ws.HIDDEN_RE.search("\x0d") is not None
    assert load("py_unicode_tables")["ignorecase_ascii"]["k"] == [0x212a] and load("py_unicode_tables")["ignorecase_ascii"]["s"] == [0x17f]


# --- the rules that live as inline expressions in the engine: the vectors mirror them, so pin the lines --------------------------

def _src(rel: str) -> str:
    return (vectorlib.HERE.parents[1] / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.mark.parametrize("rel, snippet", [
    ("src/assistant_bridge/watch/pipeline.py", 'if any(ws.AGENT_CHANGING_TOOLS.fullmatch(t) for t in s["tools"]) or s.get("actions"):'),
    ("src/assistant_bridge/watch/pipeline.py", "write = ws.is_write(op)"),
    ("src/assistant_bridge/watch/pipeline.py", "if op in ws.NOT_FOR_WATCHERS:"),
    ("src/assistant_bridge/watch/engine.py", 'if status == "failed" and row is not None and st.actions == 0 and error and TRANSIENT.search(error):'),
    ("src/assistant_bridge/watch/engine.py", "if attempts < len(RETRY_DELAYS) and not (w.spec.social and self._waiting_too_long(w)):"),
    ("src/assistant_bridge/watch/engine.py", "RETRY_DELAYS = (60, 300, 1800)"),
    ("src/assistant_bridge/watch/engine.py", 'if text.startswith("the AI call failed:"):'),
    ("src/assistant_bridge/watch/engine.py", 'transient = not text.startswith("the AI\'s answer") and bool(TRANSIENT.search(text))'),
    ("src/ampi_tools/server.py", 'if t.startswith("Bash(") and t[5:].split(":")[0] in ws.PROPOSE_FORBIDDEN_BASH]'),
    ("src/assistant_bridge/watch/migrate.py", 'and not (t.startswith("Bash(") and t[5:].split(":", 1)[0] in ws.AGENT_FORBIDDEN_BASH)]'),
])
def test_inline_rules_still_say_what_the_vectors_mirror(rel, snippet):
    assert snippet in _src(rel), f"{rel} no longer contains: {snippet}  (update watch_spec_vectors.py and regenerate)"


def test_regex_probe_files_cover_the_dollar_patterns():
    probes = load("py_regex_probes")["cases"]
    pats = {c["input"]["pattern"] for c in probes}
    for needle in (r"^[a-z0-9][a-z0-9_-]{0,39}$", r"^([01]\d|2[0-3]):[0-5]\d$", r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", r"(^|[\s/])(browse|info|checkout|payment)([\s:]|$)"):
        assert needle in pats, needle
    # `$` matches before ONE trailing newline for match/search, never for fullmatch of the whole string
    for c in probes:
        if c["input"]["pattern"] == r"^[a-z0-9][a-z0-9_-]{0,39}$":
            for s, (m, se, fm) in zip(c["input"]["probes"], c["output"]):
                if s == "a\n":
                    assert m == [0, 1, []] and se == [0, 1, []] and fm is None
                if s == "a\n\n":
                    assert m is None and se is None and fm is None


def test_vim_newline_python_bug_vector_is_present():
    """Design S5: PACKAGE_RE.match accepts "vim\\n" in Python (the `$` quirk); fullmatch does not."""
    for c in load("py_regex_probes")["cases"]:
        if c["input"]["pattern"] == r"^[a-z0-9][a-z0-9.+-]{0,62}$":
            i = c["input"]["probes"].index("vim\n")
            m, se, fm = c["output"][i]
            assert m == [0, 3, []] and se == [0, 3, []] and fm is None
            return
    raise AssertionError("PACKAGE_RE probes missing")


def test_python_regex_module_is_the_one_the_vectors_assume():
    assert re.compile(r"\d").match("٣") is not None
