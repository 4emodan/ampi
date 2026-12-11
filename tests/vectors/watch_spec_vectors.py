"""Stage 2a contract vectors: everything the Rust `watch-spec` crate must reproduce from `watch_spec.py`.

"Contract tests first": pure Python. `gen_watch_spec_vectors.py` (Python 3.12.3 only) writes `watch_spec_*.json`,
`py_regex_inventory.json`, `py_regex_probes.json` and `py_unicode_tables.json`; `test_watch_spec_vectors.py` recomputes
every one of them with today's code and compares.

Case format of the `watch_spec_*.json` files: `{"input": ..., "output": ...}` or `{"input": ..., "error": "<exact text>"}`.
For an error that is not a `SpecError` the case also has `"error_type"` (the Python class name; `str(exception)` is the
text). Files in an input (`files`) map a path to one of: a JSON string (its UTF-8 bytes), `{"b64": "..."}` (raw bytes),
or `{"fill": "x", "n": 5}` (the fill text repeated n times, UTF-8; used for the size limits so the file stays small).
"""

from __future__ import annotations

import ast
import base64
import json
import re
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import ampi_tools.ops  # noqa: F401  (import order: avoids a circular import)
from ampi_tools import watch_spec as ws
from ampi_tools.permissions import MAX_ROLE, OUTSIDE_TOOLS, topic_scope, watcher_scope
from assistant_bridge.watch import engine as bridge_engine
from assistant_bridge.watch import pipeline as bridge_pipeline
from vectorlib import HERE, PYTHON, jsonable

GENERATOR = "tests/vectors/gen_watch_spec_vectors.py"
ROOT = HERE.parents[1]


# ----------------------------------------------------------------------------------------------------- file encoding

def enc_files(files: dict[str, Any]) -> dict[str, Any]:
    """bytes -> text when it is valid UTF-8, else {"b64"}; str and dict values pass through."""
    out: dict[str, Any] = {}
    for p, d in files.items():
        if isinstance(d, bytes):
            try:
                d = d.decode("utf-8")
            except UnicodeDecodeError:
                d = {"b64": base64.b64encode(d).decode("ascii")}
        out[p] = d
    return out


def dec_files(files: Any) -> Any:
    if not isinstance(files, dict):
        return files
    out: dict[str, Any] = {}
    for p, d in files.items():
        if isinstance(d, str):
            out[p] = d.encode("utf-8")
        elif isinstance(d, dict) and "b64" in d:
            out[p] = base64.b64decode(d["b64"])
        elif isinstance(d, dict) and "fill" in d:
            out[p] = (d["fill"] * d["n"]).encode("utf-8")
        else:
            out[p] = d  # a non-bytes value the checker must refuse (a number, null ...)
    return out


def fill(text: str, n: int) -> dict:
    return {"fill": text, "n": n}


# ------------------------------------------------------------------------------------------------------------ plumbing

class Family:
    def __init__(self, name: str, function: str, source: str, inputs: Callable[[], list], run: Callable[[Any], Any],
                 note: str = "", header: dict | None = None):
        self.name, self.function, self.source, self.run, self.note = name, function, source, run, note
        self.header = header or {}
        self._inputs = inputs

    @property
    def inputs(self) -> list:
        return self._inputs()


def compute(run: Callable[[Any], Any], inp: Any) -> dict:
    """One case as the file holds it: the input and either its output or the exact error text."""
    try:
        out = jsonable(run(inp))
    except ws.SpecError as e:
        return {"input": jsonable(inp), "error": str(e)}
    except Exception as e:  # noqa: BLE001 - a port must know which inputs crash Python too
        return {"input": jsonable(inp), "error": str(e), "error_type": type(e).__name__}
    return {"input": jsonable(inp), "output": out}


FAMILIES: list[Family] = []


def family(name: str, function: str, source: str, note: str = "", header: dict | None = None):
    """family(...)(inputs_function)(run_function) registers one vector file."""
    def deco(inputs: Callable[[], list]):
        def reg(run: Callable[[Any], Any]):
            FAMILIES.append(Family(name, function, source, inputs, run, note, header))
            return run
        return reg
    return deco


# --------------------------------------------------------------------------------------------------- spec text builders

TOP = 'name = "w"\ndescription = "d"\n'
NOTIFY = 'id = "n"\ntype = "notify"\ntext = "hi"'


def doc(trig: tuple[str, ...] = ('type = "manual"',), steps: tuple[str, ...] = (NOTIFY,), top: str = TOP, tail: str = "") -> str:
    out = [top]
    for t in trig:
        out.append("\n[[triggers]]\n" + t + "\n")
    for s in steps:
        out.append("\n[[steps]]\n" + s + "\n")
    out.append(tail)
    return "".join(out)


def pc(label: str, text: str | bytes, extra: dict[str, Any] | None = None, expected: str | None = None) -> dict:
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    return {"note": label, "files": enc_files({"watcher.toml": data, **(extra or {})}), "expected_name": expected}


def T(label: str, trigger: str, **kw: Any) -> dict:
    return pc(label, doc(trig=(trigger,), **kw))


def S(label: str, *steps: str, extra: dict[str, Any] | None = None, trig: tuple[str, ...] = ('type = "manual"',),
      tail: str = "") -> dict:
    return pc(label, doc(trig=trig, steps=steps, tail=tail), extra)


def raw_files(label: str, files: dict[str, Any], expected: str | None = None) -> dict:
    return {"note": label, "files": enc_files(files), "expected_name": expected}


PY = {"lib/m.py": "print()"}
PROMPT = {"prompts/p.md": "Do it."}
TEMPLATE = {"templates/t.txt": "hi {{item.x}}"}


def script(extra_lines: str = "", run: str = "lib/m", sid: str = "sc") -> str:
    return f'id = "{sid}"\ntype = "script"\nrun = "{run}"\n{extra_lines}'


def llm(extra_lines: str = "", sid: str = "ai", mode: str | None = None, prompt: str = "prompts/p.md",
        schema: str | None = 'schema = { a = "text:10" }') -> str:
    return (f'id = "{sid}"\ntype = "llm"\n' + (f'mode = "{mode}"\n' if mode else "") + f'prompt = "{prompt}"\n'
            + (schema + "\n" if schema else "") + extra_lines)


def agent(extra_lines: str = "", sid: str = "ag") -> str:
    return llm(extra_lines, sid=sid, mode="agent", schema=None)


def adapter(op: str = "gmail.show", extra_lines: str = "", sid: str = "ad") -> str:
    return f'id = "{sid}"\ntype = "adapter"\nop = "{op}"\n{extra_lines}'


def notify_md(sid: str = "nm") -> str:
    return f'id = "{sid}"\ntype = "notify"\ntext = "x"\nformat = "markdown"'


def web(extra_lines: str = "", url: str = "https://example.com/x", sid: str = "wb") -> str:
    return f'id = "{sid}"\ntype = "web"\nurl = "{url}"\n{extra_lines}'


# ============================================================================================================= parse

def parse_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    # --- valid documents: every default and every normalisation
    add(pc("minimal manual + notify text", doc()))
    add(pc("expected name matches", doc(), expected="w"))
    add(pc("expected name differs", doc(), expected="other"))
    add(pc("expected name is the empty string", doc(), expected=""))
    add(T("time.every defaults", 'type = "time.every"\nminutes = 1'))
    add(T("time.every 10080 (maximum)", 'type = "time.every"\nminutes = 10080'))
    add(T("time.every float", 'type = "time.every"\nminutes = 2.5'))
    add(T("time.every batch/latest_only/ttl given", 'type = "time.every"\nminutes = 5\nbatch = true\nlatest_only = false\nttl_minutes = 43200'))
    add(T("time.at sorted, deduped, days lowercased and cut to 3 letters",
          'type = "time.at"\nat = ["18:45", "07:30", "07:30"]\ndays = ["Monday", "FRI", "monkey", "Thursday "]'))
    add(T("time.at default days", 'type = "time.at"\nat = "09:00"'))
    add(T("time.at days given as one text", 'type = "time.at"\nat = ["09:00"]\ndays = "sat"'))
    add(T("time.at Arabic-Indic digits pass TIME_RE (\\d is Unicode)", 'type = "time.at"\nat = ["0\\u0663:00", "1\\u0663:5\\u0663"]'))
    add(T("time.at padding makes the text longer than 5 characters: refused before stripping", 'type = "time.at"\nat = [" 09:00 ", "\\u00a009:30\\u00a0"]'))
    add(T("time.at duplicate days kept", 'type = "time.at"\nat = ["09:00"]\ndays = ["mon", "mon", "MON"]'))
    add(T("manual with batch", 'type = "manual"\nbatch = true'))
    add(T("gmail.new defaults", 'type = "gmail.new"\nquery = "in:inbox"'))
    add(T("gmail.new query is stripped, tab kept", 'type = "gmail.new"\nquery = "  from:me\\tx  "'))
    add(T("gmail.new query with U+2028, U+0085, NBSP inside (not HIDDEN)", 'type = "gmail.new"\nquery = "a\\u2028b\\u0085c\\u00a0d"'))
    add(T("gmail.new query of 500 emoji (500 code points, 2000 UTF-8 bytes)", 'type = "gmail.new"\nquery = "' + "\U0001F600" * 500 + '"'))
    add(T("gmail.new every_minutes 1", 'type = "gmail.new"\nquery = "q"\nevery_minutes = 1'))
    add(T("todoist.new", 'type = "todoist.new"\nfilter = "today | overdue"\nevery_minutes = 1440'))
    add(T("telegram.new", 'type = "telegram.new"\nchat = "@chan"\nevery_minutes = 2.5'))
    add(T("youtube.new minimum 15", 'type = "youtube.new"\nchannels = "UCx"\nevery_minutes = 15'))
    add(T("threads.reply defaults", 'type = "threads.reply"'))
    add(T("instagram.comment minimum 10", 'type = "instagram.comment"\nevery_minutes = 10'))
    add(T("device.notification", 'type = "device.notification"\napp = "com.wolt.android"'))
    add(T("device.notification short package", 'type = "device.notification"\napp = "a.b"'))
    add(T("device.notification near-miss of the Telegram words", 'type = "device.notification"\napp = "com.tele.gram"'))
    add(T("web.change defaults (latest_only true)", 'type = "web.change"\nurl = "https://example.com/preise?x=\\u00fc"'))
    add(T("web.change ignore list", 'type = "web.change"\nurl = "https://abcd"\nignore = ["\\\\d+", "(?i)ad"]'))
    add(T("web.change ignore as one text", 'type = "web.change"\nurl = "https://abcd"\nignore = "x+"'))
    add(T("web.change url with 490 chars after https://", 'type = "web.change"\nurl = "https://' + "a" * 490 + '"'))
    add(pc("five triggers", doc(trig=('type = "manual"',) * 5)))
    add(pc("every field of top level", doc(top='name = "a-b_c0"\ndescription = "  padded  "\nuses = [" home.location ", "me.email", "card-main"]\n')))
    add(pc("description of 500 emoji", doc(top='name = "w"\ndescription = "' + "\U0001F600" * 500 + '"\n')))
    add(pc("name of 40 characters", doc(top='name = "' + "a" * 40 + '"\ndescription = "d"\n')))
    add(pc("name starting with a digit", doc(top='name = "0a"\ndescription = "d"\n')))
    add(pc("uses as one text", doc(top='name = "w"\ndescription = "d"\nuses = "home"\n')))
    add(pc("uses three parts", doc(top='name = "w"\ndescription = "d"\nuses = ["a.b.c", "xy"]\n')))
    add(pc("limits given", doc(tail='\n[limits]\nruns_per_day = 5000\nllm_calls_per_day = 0\nactions_per_day = 1000\nrun_timeout = 3600\n')))
    add(pc("limits floats are cut", doc(tail='\n[limits]\nruns_per_day = 10.9\nrun_timeout = 1e1\n')))
    add(pc("limits table given empty", doc(tail="\n[limits]\n")))
    add(pc("CRLF line endings", doc().replace("\n", "\r\n")))
    add(pc("comments and odd spacing", "# c\n" + doc().replace("=", "  =  ") + "\n# end"))
    add(pc("TOML escapes in text", doc(steps=('id = "n"\ntype = "notify"\ntext = "tab\\there \\u00e9 \\U0001F600 \\\\ \\""',))))
    add(pc("TOML literal and multiline strings", doc(steps=("id = 'n'\ntype = 'notify'\ntext = '''\nline one\n  line two  \n'''",))))
    add(pc("a 256 KB script is allowed", doc(steps=(script(),)), {"lib/m.py": fill("a", ws.MAX_FILE)}))
    add(pc("script lib/ and scripts/ forms",
           doc(steps=(script(run="lib/m.py", sid="a"), script(run="scripts/s", sid="b"), script(run="scripts/S_1-x", sid="c")),
               ), {"lib/m.py": "1", "scripts/s.py": "2", "scripts/S_1-x.py": "3"}))
    add(pc("script with args table, actions and timeout", doc(steps=(script(
        'args = { patterns = ["x"], n = 123456789012345678901234567890, f = 1.0, nested = { a = [1, "two", 3.5, true] } }\n'
        'timeout = 120\nactions = [{ op = "todoist.add", project = "Inbox" }, { op = "gmail.search" }]'),)), PY))
    add(pc("script on_error continue + when", doc(steps=(NOTIFY, script('on_error = "continue"\nwhen = { path = "steps.n.text", exists = true }')), ), PY))
    add(pc("llm structured defaults", doc(steps=(llm(),)), PROMPT))
    add(pc("llm structured with outcomes list and all field forms", doc(steps=(llm(
        'timeout = 10', schema='schema = { outcome = ["info", "urgent"], t = "text", n = "int?", f = "number", b = "bool", '
                              'l = "list[text:50]:5?", e = "enum[a|b c|d-e]", i = "list[int]:3", m = "list[number:5]:2" }'),)), PROMPT))
    add(pc("llm agent defaults", doc(steps=(agent(),)), PROMPT))
    add(pc("llm agent with tools, actions, schema, turns", doc(steps=(agent(
        'tools = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Skill", "Edit", "Write", "Bash(ls:*)", "Bash(ls:*) ", "Read"]\n'
        'max_turns = 2.9\ntimeout = 1800\nactions = [{ op = "gmail.label", id = "x" }, { op = "gmail.send", to = ["a@x", "b@x"] }]\n'
        'schema = { a = "bool" }\ninput = "{{item.text}} {{run.id}} {{watcher.name}}"'),)), PROMPT))
    add(pc("llm model ids", doc(steps=(llm(sid="a").replace('type = "llm"\n', 'type = "llm"\nmodel = "claude-3-5-sonnet-20241022"\n'),
                                       llm(sid="b").replace('type = "llm"\n', 'type = "llm"\nmodel = "opus"\n'),
                                       llm(sid="c").replace('type = "llm"\n', 'type = "llm"\nmodel = "claude-' + "a" * 57 + '"\n'))), PROMPT))
    add(pc("llm input of any type is kept", doc(steps=(llm('input = { a = [1, "{{item.x}}"], b = 2 }'),)), PROMPT))
    add(pc("adapter defaults", doc(steps=(adapter(),))))
    add(pc("adapter write op with templated route", doc(steps=(adapter("telegram.send", 'args = { chat = "{{item.chat}}", text = "hi" }'),))))
    add(pc("adapter timeout 900", doc(steps=(adapter(extra_lines="timeout = 900\nargs = {}"),))))
    add(pc("adapter unknown op shape-valid is accepted", doc(steps=(adapter("foo.bar_baz"),))))
    add(pc("notify template", doc(steps=('id = "n"\ntype = "notify"\ntemplate = "templates/t.txt"\nformat = "plain"',)), TEMPLATE))
    add(pc("notify text is stripped, multi-line, tab allowed", doc(steps=('id = "n"\ntype = "notify"\ntext = "\\n  a\\n\\tb\\n\\u00a0 "',))))
    add(pc("notify text of 4000 chars", doc(steps=('id = "n"\ntype = "notify"\ntext = "' + "x" * 4000 + '"',))))
    add(pc("web defaults", doc(steps=(web(),))))
    add(pc("web max_chars float and timeout", doc(steps=(web("max_chars = 99999.9\ntimeout = 5"),))))
    add(pc("web url max length 498", doc(steps=(web(url="https://" + "a" * 490),))))
    add(pc("step references: item, run, watcher, earlier step", doc(steps=(
        NOTIFY, 'id = "n2"\ntype = "notify"\ntext = "{{steps.n.text}} {{item.a.b.c.d.e.f}} {{run.id}} {{watcher.x}} {{ item.x }}"'))))
    add(pc("a when on a step", doc(steps=(NOTIFY, 'id = "n2"\ntype = "notify"\ntext = "x"\nwhen = { path = "steps.n.text", in = ["a", 1, true] }'))))
    add(pc("social watcher: igweb.inbox + structured AI + markdown notify", doc(steps=(
        adapter("igweb.inbox"), llm(), 'id = "n"\ntype = "notify"\ntext = "{{steps.ai.a}}"\nformat = "markdown"'), ), PROMPT))
    add(pc("social watcher: script without actions is fine", doc(steps=(adapter("igapp.inbox"), script(), notify_md())), PY))
    # --- refused: the snapshot
    add(raw_files("no files", {}))
    add(raw_files("empty watcher.toml", {"watcher.toml": ""}))
    add(raw_files("files is not a dict", {}) | {"files": None})
    add(raw_files("files is a list", {}) | {"files": ["watcher.toml"]})
    add(raw_files("no watcher.toml", {"lib/x.py": "1"}))
    add(raw_files("61 files", {"watcher.toml": doc(), **{f"lib/f{i:02d}.py": "x" for i in range(60)}}))
    add(raw_files("60 files hit the unused-file rule, not the count", {"watcher.toml": doc(), **{f"lib/f{i:02d}.py": "x" for i in range(59)}}))
    add(raw_files("file in a folder that is not allowed", {"watcher.toml": doc(), "other/x.py": "1"}))
    add(raw_files("watcher.toml as a folder", {"watcher.toml": doc(), "watcher.toml/x": "1"}))
    add(raw_files("a file named like a folder, no slash", {"watcher.toml": doc(), "scripts": "1"}))
    add(raw_files("dot-dot segment", {"watcher.toml": doc(), "lib/../x": "1"}))
    add(raw_files("non-ASCII path", {"watcher.toml": doc(), "templates/\u00e9.txt": "1"}))
    add(raw_files("path with trailing newline", {"watcher.toml": doc(), "lib/x\n": "1"}))
    add(raw_files("file not UTF-8", {"watcher.toml": doc(), "templates/b.txt": {"b64": "/w=="}}))
    add(raw_files("watcher.toml not UTF-8", {"watcher.toml": {"b64": "//4="}}))
    add(raw_files("file one byte over 256 KB", {"watcher.toml": doc(), "templates/big.txt": fill("x", ws.MAX_FILE + 1)}))
    add(raw_files("watcher.toml over 256 KB", {"watcher.toml": doc() + "#" * ws.MAX_FILE}))
    add(raw_files("eight 256 KB files and the toml: over 2 MB", {"watcher.toml": doc(), **{f"lib/f{i}.py": fill("a", ws.MAX_FILE) for i in range(8)}}))
    add(raw_files("file value is a number", {"watcher.toml": doc(), "lib/x.py": 5}))
    add(raw_files("file value is null", {"watcher.toml": doc(), "lib/x.py": None}))
    add(raw_files("watcher.toml value is a number", {"watcher.toml": 5}))
    add(raw_files("first bad file wins (order of the dict)", {"watcher.toml": doc(), "lib/a b": "1", "other/x": "1"}))
    # --- refused: the toml
    for label, text in [
        ("toml syntax", "name = "), ("toml duplicate key", 'name = "x"\nname = "y"\n'), ("toml BOM", "\ufeff" + doc()),
        ("toml NUL", doc() + "\x00"), ("toml bare CR", doc().replace("\n", "\r", 1)), ("toml lone surrogate escape", doc().replace('"d"', '"\\ud800"')),
        ("toml bad escape", doc().replace('"d"', '"\\q"')), ("toml unterminated string", 'name = "x'),
        ("toml invalid date", doc() + "x = 2020-13-45"), ("toml table redefined", doc() + "\n[limits]\n[limits]\n"),
        ("toml dotted key conflict", 'a.b = 1\na = 2\n'), ("toml control character in string", doc().replace('"d"', '"a\x01b"')),
        ("toml int overflow-ish literal", doc() + "x = 0x"), ("TOML 1.0 only: inline table trailing comma", doc() + "x = {a = 1,}"), ("TOML 1.0 only: newline inside an inline table", doc() + "x = {a = 1,\n b = 2}"), ("TOML 1.0 only: x escape", doc().replace('"d"', '"\\x41"')),
        ("TOML 1.0 only: e escape", doc().replace('"d"', '"\\e"')), ("TOML 1.0 only: time without seconds", doc() + "x = 07:32"),
        ("toml error on a later line and column", doc() + "\n\n   bad line here"),
        ("toml non-ASCII before the error", 'name = "gr\u00fc\u00dfe"\ndescription = "\U0001F600"\nbad bad'),
    ]:
        add(pc(label, text))
    add(pc("unknown top-level field", doc(top=TOP + "extra = 1\n")))
    add(pc("two unknown top-level fields are sorted", doc(top=TOP + "zeta = 1\nalpha = 2\n")))
    add(pc("name missing", doc(top='description = "d"\n')))
    add(pc("name not text", doc(top='name = 5\ndescription = "d"\n')))
    for label, name in [("uppercase", "Tick"), ("41 characters", "a" * 41), ("leading dash", "-a"), ("leading underscore", "_a"),
                        ("space", "a b"), ("empty", ""), ("trailing newline", "a\\n"), ("fullwidth letter", "\\uff41"),
                        ("accented", "caf\\u00e9"), ("Arabic digit", "a\\u0663"), ("dot", "a.b"), ("combining mark", "a\\u0301")]:
        add(pc(f"name {label}", doc(top=f'name = "{name}"\ndescription = "d"\n')))
    for label, d in [("missing", None), ("blank", '"   "'), ("empty", '""'), ("not text", "5"), ("501 characters", '"' + "x" * 501 + '"'),
                     ("501 emoji", '"' + "\U0001F600" * 501 + '"'), ("newline", '"a\\nb"'), ("CR", '"a\\rb"'), ("zero-width space", '"zero\\u200bwidth"'),
                     ("RTL override", '"a\\u202eb"'), ("BOM inside", '"a\\ufeffb"'), ("NUL", '"a\\u0000b"'), ("ESC", '"a\\u001bb"'),
                     ("DEL", '"a\\u007fb"'), ("vertical tab", '"a\\u000bb"'), ("tab is fine", '"a\\tb"'), ("word joiner", '"a\\u2060b"'),
                     ("U+2066 isolate", '"a\\u2066b"'), ("U+206a (not in HIDDEN: range ends at 2069)", '"a\\u206ab"'),
                     ("U+2028 line separator is fine", '"a\\u2028b"'), ("U+00ad soft hyphen is fine", '"a\\u00adb"'), ("U+180e is fine", '"a\\u180eb"')]:
        add(pc(f"description {label}", doc(top='name = "w"\n' + ("" if d is None else f"description = {d}\n"))))
    for label, u in [("not a list of texts", "5"), ("21 items", "[" + ", ".join(['"a"'] * 21) + "]"), ("empty item", '[""]'),
                     ("item of 61 chars", '["' + "a" * 61 + '"]'), ("bad entry (space, capitals)", '["Bad Entry"]'), ("four parts", '["a.b.c.d"]'),
                     ("starts with digit", '["1a"]'), ("hyphen in field", '["x.a-b"]'), ("32-char entry", '["' + "a" * 32 + '"]'),
                     ("accented", '["caf\\u00e9"]'), ("trailing newline", '["a\\n"]'), ("list holding a number", "[1]"), ("empty field part", '["a."]'),
                     ("field longer than 20", '["a.' + "b" * 21 + '"]'), ("entry of 31 chars is fine", '["' + "a" * 31 + '"]'),
                     ("hidden character", '["a\\u200bb"]'), ("a table", "{a = 1}")]:
        add(pc(f"uses {label}", doc(top=TOP + f"uses = {u}\n")))
    add(pc("triggers missing", 'name = "w"\ndescription = "d"\n\n[[steps]]\n' + NOTIFY + "\n"))
    add(pc("triggers is a table, not a list", TOP + "\n[triggers]\ntype = \"manual\"\n\n[[steps]]\n" + NOTIFY + "\n"))
    add(pc("triggers empty list", TOP + "triggers = []\n\n[[steps]]\n" + NOTIFY + "\n"))
    add(pc("six triggers", doc(trig=('type = "manual"',) * 6)))
    add(pc("a trigger that is not a table", TOP + 'triggers = ["manual"]\n\n[[steps]]\n' + NOTIFY + "\n"))
    add(pc("steps missing", TOP + '\n[[triggers]]\ntype = "manual"\n'))
    add(pc("steps empty", TOP + 'steps = []\n\n[[triggers]]\ntype = "manual"\n'))
    add(pc("31 steps", doc(steps=tuple(f'id = "s{i}"\ntype = "notify"\ntext = "x"' for i in range(31)))))
    add(pc("30 steps are fine", doc(steps=tuple(f'id = "s{i}"\ntype = "notify"\ntext = "x"' for i in range(30)))))
    add(pc("a step that is not a table", TOP + 'steps = [1]\n\n[[triggers]]\ntype = "manual"\n'))
    # --- refused: triggers
    for label, t in [
        ("type missing", 'minutes = 1'), ("type unknown", 'type = "time.sometimes"'), ("type not text", 'type = 5'), ("type is a list", 'type = ["manual"]'),
        ("type has different case", 'type = "Manual"'),
        ("every minutes missing", 'type = "time.every"'), ("every minutes 0", 'type = "time.every"\nminutes = 0'),
        ("every minutes 0.99", 'type = "time.every"\nminutes = 0.99'), ("every minutes 10081", 'type = "time.every"\nminutes = 10081'),
        ("every minutes text", 'type = "time.every"\nminutes = "10"'), ("every minutes true", 'type = "time.every"\nminutes = true'),
        ("every minutes nan", 'type = "time.every"\nminutes = nan'), ("every minutes inf", 'type = "time.every"\nminutes = inf'),
        ("every minutes huge int", 'type = "time.every"\nminutes = 99999999999999999999999999999999999999999'),
        ("every minutes a date", 'type = "time.every"\nminutes = 2020-01-01'),
        ("every unknown field", 'type = "time.every"\nminutes = 5\nfoo = 1'), ("every has every_minutes", 'type = "time.every"\nminutes = 5\nevery_minutes = 5'),
        ("every two unknown fields sorted", 'type = "time.every"\nminutes = 5\nzz = 1\naa = 2'),
        ("at missing", 'type = "time.at"'), ("at empty", 'type = "time.at"\nat = []'), ("at 25:00", 'type = "time.at"\nat = ["25:00"]'),
        ("at 24:00", 'type = "time.at"\nat = ["24:00"]'), ("at 12:60", 'type = "time.at"\nat = ["12:60"]'), ("at 9:00", 'type = "time.at"\nat = ["9:00"]'),
        ("at 09:00:00", 'type = "time.at"\nat = ["09:00:00"]'), ("at 09:000 is too long", 'type = "time.at"\nat = ["09:000"]'),
        ("at 25 entries", 'type = "time.at"\nat = [' + ", ".join(['"09:00"'] * 25) + "]"), ("at 24 entries are fine", 'type = "time.at"\nat = [' + ", ".join(['"09:00"'] * 24) + "]"),
        ("at fullwidth digits", 'type = "time.at"\nat = ["\\uff10\\uff19:00"]'), ("at one bad of two", 'type = "time.at"\nat = ["09:00", "9:0"]'),
        ("at with a number", 'type = "time.at"\nat = [900]'), ("at with newline", 'type = "time.at"\nat = ["09:00\\n"]'),
        ("at with NUL", 'type = "time.at"\nat = ["09:\\u000000"]'), ("at with RTL mark", 'type = "time.at"\nat = ["09:00\\u200f"]'),
        ("at empty text", 'type = "time.at"\nat = [""]'), ("at only spaces", 'type = "time.at"\nat = ["     "]'),
        ("days empty", 'type = "time.at"\nat = ["09:00"]\ndays = []'), ("days xyz", 'type = "time.at"\nat = ["09:00"]\ndays = ["xyz"]'),
        ("days mo", 'type = "time.at"\nat = ["09:00"]\ndays = ["mo"]'), ("days 8 entries", 'type = "time.at"\nat = ["09:00"]\ndays = ["mon","tue","wed","thu","fri","sat","sun","mon"]'),
        ("days of 10 chars", 'type = "time.at"\nat = ["09:00"]\ndays = ["wednesdayy"]'), ("days empty text", 'type = "time.at"\nat = ["09:00"]\ndays = [""]'),
        ("days number", 'type = "time.at"\nat = ["09:00"]\ndays = 5'), ("days Turkish dotted I", 'type = "time.at"\nat = ["09:00"]\ndays = ["\\u0130"]'),
        ("days with newline", 'type = "time.at"\nat = ["09:00"]\ndays = ["mon\\n"]'), ("days Kelvin sign lowercases", 'type = "time.at"\nat = ["09:00"]\ndays = ["\\u212aon"]'),
        ("at unknown field", 'type = "time.at"\nat = ["09:00"]\nminutes = 5'),
        ("manual with every_minutes", 'type = "manual"\nevery_minutes = 5'), ("manual with unknown", 'type = "manual"\nx = 1'),
        ("gmail without query", 'type = "gmail.new"'), ("gmail query empty", 'type = "gmail.new"\nquery = ""'), ("gmail query blank", 'type = "gmail.new"\nquery = "  \\u00a0 "'),
        ("gmail query a number", 'type = "gmail.new"\nquery = 5'), ("gmail query 501", 'type = "gmail.new"\nquery = "' + "q" * 501 + '"'),
        ("gmail query newline", 'type = "gmail.new"\nquery = "a\\nb"'), ("gmail query RTL override", 'type = "gmail.new"\nquery = "a\\u202eb"'),
        ("gmail query NUL", 'type = "gmail.new"\nquery = "a\\u0000b"'), ("gmail query zero-width joiner", 'type = "gmail.new"\nquery = "a\\u200db"'),
        ("gmail query combining mark only", 'type = "gmail.new"\nquery = "\\u0301"'),
        ("gmail every 0.5", 'type = "gmail.new"\nquery = "q"\nevery_minutes = 0.5'), ("gmail every 1441", 'type = "gmail.new"\nquery = "q"\nevery_minutes = 1441'),
        ("gmail every text", 'type = "gmail.new"\nquery = "q"\nevery_minutes = "5"'), ("gmail unknown field", 'type = "gmail.new"\nquery = "q"\nfilter = "x"'),
        ("gmail ignore field", 'type = "gmail.new"\nquery = "q"\nignore = ["x"]'),
        ("todoist without filter", 'type = "todoist.new"'), ("telegram chat a number", 'type = "telegram.new"\nchat = 12345'),
        ("telegram every 0.9", 'type = "telegram.new"\nchat = "me"\nevery_minutes = 0.9'),
        ("youtube channels a list", 'type = "youtube.new"\nchannels = ["UCx"]'), ("youtube every 14", 'type = "youtube.new"\nchannels = "UCx"\nevery_minutes = 14'),
        ("threads every 9.9", 'type = "threads.reply"\nevery_minutes = 9.9'), ("threads with a source", 'type = "threads.reply"\nquery = "x"'),
        ("instagram every 5", 'type = "instagram.comment"\nevery_minutes = 5'),
        ("device without app", 'type = "device.notification"'), ("device app com", 'type = "device.notification"\napp = "com"'),
        ("device app starts with a digit", 'type = "device.notification"\napp = "1com.x"'), ("device app has a dash", 'type = "device.notification"\napp = "com.my-app.x"'),
        ("device app trailing dot", 'type = "device.notification"\napp = "com.x."'), ("device app 10 parts", 'type = "device.notification"\napp = "a.b.c.d.e.f.g.h.i.j"'),
        ("device app 9 parts is fine", 'type = "device.notification"\napp = "a.b.c.d.e.f.g.h.i"'),
        ("device app first part 62 chars", 'type = "device.notification"\napp = "a' + "b" * 61 + '.x"'),
        ("device telegram", 'type = "device.notification"\napp = "org.telegram.messenger"'),
        ("device Telegram upper case", 'type = "device.notification"\napp = "ORG.TELEGRAM.X"'),
        ("device challegram", 'type = "device.notification"\napp = "com.challegram.x"'), ("device nekogram", 'type = "device.notification"\napp = "com.nekogram.x"'),
        ("device nekox", 'type = "device.notification"\napp = "com.NekoX.x"'), ("device nagram", 'type = "device.notification"\napp = "com.nagram.x"'),
        ("device exteragram", 'type = "device.notification"\napp = "com.exteragram.x"'), ("device ayugram", 'type = "device.notification"\napp = "com.ayugram.x"'),
        ("device telegraph", 'type = "device.notification"\napp = "com.telegraph.app"'), ("device every 0.5", 'type = "device.notification"\napp = "a.b"\nevery_minutes = 0.5'),
        ("device Unicode letter in app", 'type = "device.notification"\napp = "com.caf\\u00e9.x"'),
        ("device app with trailing newline", 'type = "device.notification"\napp = "a.b\\n"'),
        ("web without url", 'type = "web.change"'), ("web http", 'type = "web.change"\nurl = "http://x.example/"'), ("web 3 chars after scheme", 'type = "web.change"\nurl = "https://abc"'),
        ("web url with a space", 'type = "web.change"\nurl = "https://example.com/a b"'), ("web url with a template", 'type = "web.change"\nurl = "https://example.com/{{item.x}}"'),
        ("web url with a brace", 'type = "web.change"\nurl = "https://example.com/}"'), ("web url with NBSP (\\s matches it)", 'type = "web.change"\nurl = "https://example.com/a\\u00a0b"'),
        ("web url with U+2028 (\\s matches it)", 'type = "web.change"\nurl = "https://example.com/a\\u2028b"'), ("web url with U+0085 (\\s matches it)", 'type = "web.change"\nurl = "https://example.com/a\\u0085b"'),
        ("web url with ideographic space (\\s matches it)", 'type = "web.change"\nurl = "https://example.com/a\\u3000b"'),
        ("web url with zero-width space", 'type = "web.change"\nurl = "https://example.com/a\\u200bb"'), ("web url with tab", 'type = "web.change"\nurl = "https://example.com/a\\tb"'),
        ("web url with a newline", 'type = "web.change"\nurl = "https://example.com/a\\nb"'), ("web url 491 after scheme", 'type = "web.change"\nurl = "https://' + "a" * 491 + '"'),
        ("web url 501 characters", 'type = "web.change"\nurl = "https://' + "a" * 493 + '"'),
        ("web url HTTPS upper case", 'type = "web.change"\nurl = "HTTPS://example.com/"'), ("web url a number", 'type = "web.change"\nurl = 5'),
        ("web ignore bad regex (", 'type = "web.change"\nurl = "https://abcd"\nignore = ["("]'), ("web ignore bad regex [", 'type = "web.change"\nurl = "https://abcd"\nignore = ["["]'),
        ("web ignore bad regex a**", 'type = "web.change"\nurl = "https://abcd"\nignore = ["a**"]'), ("web ignore bad escape", 'type = "web.change"\nurl = "https://abcd"\nignore = ["\\\\q"]'),
        ("web ignore trailing backslash", 'type = "web.change"\nurl = "https://abcd"\nignore = ["a\\\\"]'),
        ("web ignore unbalanced )", 'type = "web.change"\nurl = "https://abcd"\nignore = ["a)"]'),
        ("web ignore variable lookbehind", 'type = "web.change"\nurl = "https://abcd"\nignore = ["(?<=a+)b"]'),
        ("web ignore bad group name", 'type = "web.change"\nurl = "https://abcd"\nignore = ["(?P<1a>x)"]'),
        ("web ignore bad range", 'type = "web.change"\nurl = "https://abcd"\nignore = ["[z-a]"]'),
        ("web ignore bad repeat {2,1}", 'type = "web.change"\nurl = "https://abcd"\nignore = ["a{2,1}"]'),
        ("web ignore unknown flag group", 'type = "web.change"\nurl = "https://abcd"\nignore = ["(?z)a"]'),
        ("web ignore backreference to a missing group", 'type = "web.change"\nurl = "https://abcd"\nignore = ["\\\\1"]'),
        ("web ignore pattern with a combining mark is fine", 'type = "web.change"\nurl = "https://abcd"\nignore = ["\\u00e9\\u0301"]'),
        ("web ignore 21 entries", 'type = "web.change"\nurl = "https://abcd"\nignore = [' + ", ".join(['"x"'] * 21) + "]"),
        ("web ignore entry of 201 chars", 'type = "web.change"\nurl = "https://abcd"\nignore = ["' + "x" * 201 + '"]'),
        ("web ignore empty entry", 'type = "web.change"\nurl = "https://abcd"\nignore = [""]'), ("web ignore a number", 'type = "web.change"\nurl = "https://abcd"\nignore = [1]'),
        ("web ignore newline", 'type = "web.change"\nurl = "https://abcd"\nignore = ["a\\nb"]'),
        ("web every 9", 'type = "web.change"\nurl = "https://abcd"\nevery_minutes = 9'),
        ("batch not a bool", 'type = "manual"\nbatch = "yes"'), ("batch an int", 'type = "manual"\nbatch = 1'), ("latest_only an int", 'type = "manual"\nlatest_only = 1'),
        ("ttl 0", 'type = "manual"\nttl_minutes = 0'), ("ttl 43200.1", 'type = "manual"\nttl_minutes = 43200.1'), ("ttl text", 'type = "manual"\nttl_minutes = "5"'),
        ("trigger error is the first of several", 'type = "manual"\nbatch = 3\nttl_minutes = 0'),
    ]:
        add(T("trigger: " + label, t))
    add(pc("second trigger is the bad one", doc(trig=('type = "manual"', 'type = "gmail.new"'))))
    add(pc("first bad trigger wins", doc(trig=('type = "nope"', 'type = "gmail.new"'))))
    # --- refused: steps
    NOTES = 'id = "n"\ntype = "notify"\ntext = "x"'
    for label, s, extra in [
        ("id missing", 'type = "notify"\ntext = "x"', None), ("id uppercase", 'id = "N"\ntype = "notify"\ntext = "x"', None),
        ("id starts with digit", 'id = "1a"\ntype = "notify"\ntext = "x"', None), ("id has a dash", 'id = "a-b"\ntype = "notify"\ntext = "x"', None),
        ("id of 33 characters", 'id = "' + "a" * 33 + '"\ntype = "notify"\ntext = "x"', None), ("id of 32 characters is fine", 'id = "' + "a" * 32 + '"\ntype = "notify"\ntext = "x"', None),
        ("id a number", 'id = 5\ntype = "notify"\ntext = "x"', None), ("id with trailing newline", 'id = "a\\n"\ntype = "notify"\ntext = "x"', None),
        ("id Arabic digit", 'id = "a\\u0663"\ntype = "notify"\ntext = "x"', None), ("id with a dot", 'id = "a.b"\ntype = "notify"\ntext = "x"', None),
        ("type missing", 'id = "n"', None), ("type unknown", 'id = "n"\ntype = "nope"', None), ("type has different case", 'id = "n"\ntype = "Notify"', None),
        ("on_error retry", 'id = "n"\ntype = "notify"\ntext = "x"\non_error = "retry"', None), ("on_error a bool", 'id = "n"\ntype = "notify"\ntext = "x"\non_error = true', None),
        ("on_error list", 'id = "n"\ntype = "notify"\ntext = "x"\non_error = ["fail"]', None),
        ("step unknown field", NOTES + "\nfoo = 1", None),
        ("notify with script's field", NOTES + '\nrun = "lib/m"', None), ("notify with timeout", NOTES + "\ntimeout = 5", None),
        ("notify without template or text", 'id = "n"\ntype = "notify"', None), ("notify with both", 'id = "n"\ntype = "notify"\ntext = "x"\ntemplate = "templates/t.txt"', TEMPLATE),
        ("notify template not in templates/", 'id = "n"\ntype = "notify"\ntemplate = "lib/m.py"', PY),
        ("notify template missing", 'id = "n"\ntype = "notify"\ntemplate = "templates/missing.txt"', None),
        ("notify template empty", 'id = "n"\ntype = "notify"\ntemplate = ""', None), ("notify template 81 chars", 'id = "n"\ntype = "notify"\ntemplate = "templates/' + "a" * 71 + '"', None),
        ("notify template with newline", 'id = "n"\ntype = "notify"\ntemplate = "templates/t.txt\\n"', TEMPLATE),
        ("notify text blank", 'id = "n"\ntype = "notify"\ntext = "  \\n "', None), ("notify text not text", 'id = "n"\ntype = "notify"\ntext = 5', None),
        ("notify text 4001", 'id = "n"\ntype = "notify"\ntext = "' + "x" * 4001 + '"', None), ("notify text with CR (in HIDDEN)", 'id = "n"\ntype = "notify"\ntext = "a\\r\\nb"', None),
        ("notify text with NUL", 'id = "n"\ntype = "notify"\ntext = "a\\u0000b"', None), ("notify text with RTL override", 'id = "n"\ntype = "notify"\ntext = "a\\u202eb"', None),
        ("notify text with form feed", 'id = "n"\ntype = "notify"\ntext = "a\\u000cb"', None), ("notify text with line separator is fine", 'id = "n"\ntype = "notify"\ntext = "a\\u2028b"', None),
        ("notify format html", NOTES + '\nformat = "html"', None), ("notify format Rich", NOTES + '\nformat = "Rich"', None),
        ("notify format a number", NOTES + "\nformat = 1", None),
        ("notify with a reference to a step that does not exist", 'id = "n"\ntype = "notify"\ntext = "{{steps.zzz.x}}"', None),
        ("notify refers to itself", 'id = "n"\ntype = "notify"\ntext = "{{steps.n.x}}"', None),
        ("notify refers to steps with no id", 'id = "n"\ntype = "notify"\ntext = "{{steps}}"', None),
        ("notify with on_error fail given", 'id = "n"\ntype = "notify"\ntext = "x"\non_error = "fail"', None),
    ]:
        add(S("step: " + label, s, extra=extra))
    add(S("second step has a number id", NOTES, 'id = 1\ntype = "notify"'))
    add(S("duplicate step id", NOTES, NOTES))
    add(S("reference to a later step", 'id = "a"\ntype = "notify"\ntext = "{{steps.b.x}}"', 'id = "b"\ntype = "notify"\ntext = "x"'))
    add(S("reference to an earlier step is fine, to a later in when is not",
          'id = "a"\ntype = "notify"\ntext = "x"\nwhen = { path = "steps.b.x", exists = true }', 'id = "b"\ntype = "notify"\ntext = "x"'))
    add(S("reference inside nested args of an adapter to a later step", adapter(extra_lines='args = { a = [{ b = "{{steps.late.x}}" }] }'), 'id = "late"\ntype = "notify"\ntext = "x"'))
    add(S("reference in a declared action's value", script('actions = [{ op = "todoist.add", project = "{{steps.late.x}}" }]'),
          'id = "late"\ntype = "notify"\ntext = "x"', extra=PY))
    add(S("references in a schema are not checked", llm(schema='schema = { a = "text:10" }'), extra=PROMPT))
    add(S("reference in a llm input to a step defined later", llm('input = "{{steps.n.text}}"'), NOTES, extra=PROMPT))
    # when
    for label, w in [("not a table", '"x"'), ("no path", "{ equals = 1 }"), ("empty table", "{}"), ("path not text", "{ path = 5, exists = true }"),
                     ("path 'item'", '{ path = "item", exists = true }'), ("path watcher.x", '{ path = "watcher.x", exists = true }'),
                     ("path with 7 parts", '{ path = "item.a.b.c.d.e.f.g", exists = true }'), ("path with 6 parts is fine", '{ path = "item.a.b.c.d.e.f", exists = true }'),
                     ("path segment of 41", '{ path = "item.' + "a" * 41 + '", exists = true }'), ("path segment with a dot-space", '{ path = "item.a b", exists = true }'),
                     ("path with trailing newline", '{ path = "item.a\\n", exists = true }'), ("path segment Arabic digit is not allowed", '{ path = "item.a\\u0663", exists = true }'),
                     ("path without a form", '{ path = "item.a" }'), ("two forms", '{ path = "item.a", equals = 1, exists = true }'),
                     ("in not a list", '{ path = "item.a", in = "x" }'), ("not_in not a list", '{ path = "item.a", not_in = 5 }'),
                     ("exists false", '{ path = "item.a", exists = false }'), ("exists 1", '{ path = "item.a", exists = 1 }'),
                     ("true = false", '{ path = "item.a", true = false }'), ("false = 0", '{ path = "item.a", false = 0 }'),
                     ("unknown key", '{ path = "item.a", exists = true, extra = 1 }'), ("path to a step that does not exist", '{ path = "steps.q.a", exists = true }'),
                     ("steps.n only one part", '{ path = "steps", exists = true }')]:
        add(S("when " + label, NOTES, f'id = "m"\ntype = "notify"\ntext = "x"\nwhen = {w}'))
    for label, w in [("equals", '{ path = "item.a", equals = "x" }'), ("in", '{ path = "item.a", in = [1, "a", 2.5] }'), ("not_in empty", '{ path = "item.a", not_in = [] }'),
                     ("true", '{ path = "item.a", true = true }'), ("false", '{ path = "run.b", false = true }'), ("equals a table", '{ path = "item.a", equals = { x = 1 } }'),
                     ("steps path to an earlier step", '{ path = "steps.n.text", exists = true }')]:
        add(S("when ok: " + label, NOTES, f'id = "m"\ntype = "notify"\ntext = "x"\nwhen = {w}'))
    # script
    for label, s, extra in [
        ("run missing", 'id = "sc"\ntype = "script"', PY), ("run lib/ with upper case", script(run="lib/M"), {"lib/M.py": "1"}),
        ("run scripts/ starting with a dash", script(run="scripts/-x"), PY), ("run with ..", script(run="scripts/../x"), PY),
        ("run with .py.py", script(run="lib/m.py.py"), PY), ("run elsewhere", script(run="other/m"), PY), ("run without a folder", script(run="m"), PY),
        ("run with a nested folder", script(run="lib/a/b"), PY), ("run lib name with a dash", script(run="lib/a-b"), {"lib/a-b.py": "1"}),
        ("run lib name of 42 chars", script(run="lib/a" + "b" * 41), PY), ("run lib name of 41 chars is missing", script(run="lib/a" + "b" * 40), PY),
        ("run scripts name of 42 chars", script(run="scripts/a" + "b" * 41), PY), ("run with trailing space is stripped, then missing", script(run="lib/m "), None),
        ("run with newline", script(run="lib/m\\n"), PY), ("run a number", 'id = "sc"\ntype = "script"\nrun = 5', PY),
        ("run 81 chars", script(run="lib/" + "a" * 77), PY), ("run file missing", script(run="lib/nope"), PY),
        ("run with the .py extension in files but missing without", script(run="scripts/nope.py"), PY),
        ("args a list", script("args = [1]"), PY), ("actions a table", script("actions = { op = \"x\" }"), PY),
        ("actions 11 entries", script("actions = [" + ", ".join(['{ op = "gmail.search" }'] * 11) + "]"), PY),
        ("timeout 0.5", script("timeout = 0.5"), PY), ("timeout 121", script("timeout = 121"), PY), ("timeout text", script('timeout = "60"'), PY),
        ("script with steps field", script('tools = ["Read"]'), PY), ("script with prompt", script('prompt = "prompts/p.md"'), PY),
    ]:
        add(S("script: " + label, s, extra=extra))
    for label, a in [
        ("action not a table", "5"), ("action without op", "{ project = 1 }"), ("op not text", "{ op = 5 }"),
        ("op not for watchers: wolt.order", '{ op = "wolt.order" }'), ("op not for watchers: info.reveal", '{ op = "info.reveal" }'),
        ("op not for watchers: igweb.like (social write)", '{ op = "igweb.like" }'), ("op not for watchers: igweb.feed (social read)", '{ op = "igweb.feed" }'),
        ("op not for watchers: gmail.download", '{ op = "gmail.download" }'), ("op not for watchers: device.clear", '{ op = "device.clear" }'),
        ("op not for watchers: checkout.submit", '{ op = "checkout.submit" }'), ("op not for watchers: firefox.open", '{ op = "firefox.open" }'),
        ("read op with an extra field", '{ op = "gmail.search", query = "x" }'), ("write op with an unknown field", '{ op = "todoist.add", content = "x" }'),
        ("write op with a route", '{ op = "gmail.send", to = "a@x" }'), ("two unknown fields sorted", '{ op = "gmail.send", z = 1, a = 2 }'),
        ("checkout.open without site", '{ op = "checkout.open" }'), ("checkout.open http site", '{ op = "checkout.open", site = "http://shop.example" }'),
        ("checkout.open site upper case", '{ op = "checkout.open", site = "https://Shop.example" }'), ("checkout.open site with a path", '{ op = "checkout.open", site = "https://shop.example/x" }'),
        ("checkout.open site with a trailing slash", '{ op = "checkout.open", site = "https://shop.example/" }'), ("checkout.open site too short", '{ op = "checkout.open", site = "https://ab" }'),
        ("checkout.open site with port 99999", '{ op = "checkout.open", site = "https://shop.example:99999" }'), ("checkout.open site with port 123456", '{ op = "checkout.open", site = "https://shop.example:123456" }'),
        ("checkout.open site with a number", '{ op = "checkout.open", site = 5 }'), ("checkout.open site with trailing newline", '{ op = "checkout.open", site = "https://shop.example\\n" }'),
        ("checkout.open site with Arabic digits in port", '{ op = "checkout.open", site = "https://shop.example:\\u0663\\u0663" }'),
        ("checkout.open site with underscore", '{ op = "checkout.open", site = "https://sh_op.example" }'), ("checkout.open site IDN", '{ op = "checkout.open", site = "https://caf\\u00e9.example" }'),
        ("checkout.open with pay limits", '{ op = "checkout.open", site = "https://shop.example", max_amount = 5 }'),
        ("checkout.pay without max_amount", '{ op = "checkout.pay", site = "https://shop.example" }'), ("checkout.pay max_amount 0", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 0 }'),
        ("checkout.pay max_amount 0.009", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 0.009 }'), ("checkout.pay max_amount 100000.01", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 100000.01 }'),
        ("checkout.pay max_amount text", '{ op = "checkout.pay", site = "https://shop.example", max_amount = "5" }'), ("checkout.pay max_amount true", '{ op = "checkout.pay", site = "https://shop.example", max_amount = true }'),
        ("checkout.pay per_week 0", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, per_week = 0 }'), ("checkout.pay per_week 51", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, per_week = 51 }'),
        ("checkout.pay per_month 0", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, per_month = 0 }'), ("checkout.pay per_month 201", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, per_month = 201 }'),
        ("checkout.pay card with a space", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = "my card" }'), ("checkout.pay card upper case", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = "Card" }'),
        ("checkout.pay card of 32 chars", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = "' + "a" * 32 + '" }'), ("checkout.pay card a number", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = 5 }'),
        ("checkout.pay card trailing newline", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = "a\\n" }'), ("checkout.pay card empty", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, card = "" }'),
        ("checkout.pay item 121 chars", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, item = "' + "i" * 121 + '" }'), ("checkout.pay item with newline", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, item = "a\\nb" }'),
        ("checkout.pay item blank", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, item = " " }'), ("checkout.pay unknown field", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5, color = 1 }'),
    ]:
        add(S("declared action: " + label, script(f"actions = [{a}]"), extra=PY))
    for label, a in [
        ("checkout.pay all limits", '{ op = "checkout.pay", site = "https://shop.example:8443", max_amount = 12.5, per_week = 3, per_month = 10, card = "card-main", item = "  milk  " }'),
        ("checkout.pay defaults", '{ op = "checkout.pay", site = "https://shop.example", max_amount = 5 }'),
        ("checkout.pay int amounts", '{ op = "checkout.pay", site = "https://a.b", max_amount = 100000, per_week = 50, per_month = 200 }'),
        ("checkout.open", '{ op = "checkout.open", site = "https://shop.example" }'), ("checkout.close", '{ op = "checkout.close", site = "https://x.yz" }'),
        ("route fixed, list and star", '{ op = "todoist.add", project = "Inbox", section = ["a", "b"], parent = "*" }'),
        ("subject accepted", '{ op = "todoist.complete", id = "123" }'), ("unknown op accepts only op", '{ op = "foo.bar" }'),
        ("telegram.send with a numeric chat", '{ op = "telegram.send", chat = -100123 }'),
        ("route given as a table (not checked)", '{ op = "gmail.send", to = { a = 1 } }'),
    ]:
        add(S("declared action ok: " + label, script(f"actions = [{a}]"), extra=PY))
    # llm
    for label, s, extra in [
        ("prompt missing", 'id = "ai"\ntype = "llm"\nschema = { a = "bool" }', PROMPT), ("prompt not in prompts/", llm(prompt="lib/m.py"), PY),
        ("prompt file missing", llm(prompt="prompts/missing.md"), PROMPT), ("prompt a number", 'id = "ai"\ntype = "llm"\nprompt = 5\nschema = { a = "bool" }', PROMPT),
        ("prompt 81 chars", llm(prompt="prompts/" + "a" * 73), PROMPT), ("prompt with a prefix lookalike", llm(prompt="prompts"), PROMPT),
        ("mode unknown", llm(mode="chat"), PROMPT), ("mode a number", 'id = "ai"\ntype = "llm"\nmode = 1\nprompt = "prompts/p.md"', PROMPT),
        ("model gpt", llm("model = \"gpt\""), PROMPT), ("model Opus upper case", llm('model = "Opus"'), PROMPT), ("model empty", llm('model = ""'), PROMPT),
        ("model 65 chars", llm('model = "' + "a" * 65 + '"'), PROMPT), ("model claude-ab", llm('model = "claude-ab"'), PROMPT),
        ("model claude- with 58 chars after (64+1 > limit)", llm('model = "claude-' + "a" * 58 + '"'), PROMPT),
        ("model claude-ABC", llm('model = "claude-ABC"'), PROMPT), ("model claude-a_b_c underscore", llm('model = "claude-a_b_c"'), PROMPT),
        ("model with trailing newline", llm('model = "haiku\\n"'), PROMPT), ("model a number", llm("model = 5"), PROMPT),
        ("model with a padded name is stripped", llm('model = " haiku "'), PROMPT),
        ("structured with tools", llm('tools = ["Read"]'), PROMPT), ("structured with actions", llm("actions = []"), PROMPT),
        ("structured with max_turns", llm("max_turns = 3"), PROMPT), ("structured without schema", llm(schema=None), PROMPT),
        ("structured schema empty", llm(schema="schema = {}"), PROMPT), ("structured schema not a table", llm(schema='schema = "x"'), PROMPT),
        ("structured schema 21 fields", llm(schema="schema = { " + ", ".join(f'f{i} = "bool"' for i in range(21)) + " }"), PROMPT),
        ("structured schema 20 fields", llm(schema="schema = { " + ", ".join(f'f{i} = "bool"' for i in range(20)) + " }"), PROMPT),
        ("structured timeout 9", llm("timeout = 9"), PROMPT), ("structured timeout 601", llm("timeout = 601"), PROMPT),
        ("structured with unknown field", llm("temperature = 1"), PROMPT),
        ("agent timeout 29", agent("timeout = 29"), PROMPT), ("agent timeout 1801", agent("timeout = 1801"), PROMPT),
        ("agent max_turns 0", agent("max_turns = 0"), PROMPT), ("agent max_turns 101", agent("max_turns = 101"), PROMPT), ("agent max_turns 0.9", agent("max_turns = 0.9"), PROMPT),
        ("agent tools a number", agent("tools = 5"), PROMPT), ("agent 31 tools", agent("tools = [" + ", ".join(['"Read"'] * 31) + "]"), PROMPT),
        ("agent tool empty", agent('tools = [""]'), PROMPT), ("agent tool 61 chars", agent('tools = ["' + "R" * 61 + '"]'), PROMPT),
        ("agent tool lower case", agent('tools = ["read"]'), PROMPT), ("agent tool Task", agent('tools = ["Task"]'), PROMPT), ("agent tool Bash alone", agent('tools = ["Bash"]'), PROMPT),
        ("agent tool Bash(*)", agent('tools = ["Bash(*)"]'), PROMPT), ("agent tool Bash with args", agent('tools = ["Bash(ls -la:*)"]'), PROMPT),
        ("agent tool Bash name with underscore", agent('tools = ["Bash(a_b:*)"]'), PROMPT), ("agent tool Bash name upper case", agent('tools = ["Bash(Ls:*)"]'), PROMPT),
        ("agent tool Bash name starts with a digit", agent('tools = ["Bash(1a:*)"]'), PROMPT), ("agent tool Bash no star", agent('tools = ["Bash(ls)"]'), PROMPT),
        ("agent tool Bash name of 32 chars", agent('tools = ["Bash(' + "a" * 32 + ':*)"]'), PROMPT), ("agent tool Read with a trailing newline", agent('tools = ["Read\\n"]'), PROMPT),
        ("agent tool with a NUL", agent('tools = ["Read\\u0000"]'), PROMPT), ("agent tool Arabic digit in Bash name", agent('tools = ["Bash(a\\u0663:*)"]'), PROMPT),
        ("agent tool Read(path)", agent('tools = ["Read(./x)"]'), PROMPT), ("agent tool WebFetch(domain:x)", agent('tools = ["WebFetch(domain:x.com)"]'), PROMPT),
        ("agent tool mcp", agent('tools = ["mcp__x__y"]'), PROMPT),
        ("agent actions 21", agent("actions = [" + ", ".join(['{ op = "gmail.search" }'] * 21) + "]"), PROMPT),
        ("agent actions not a list", agent("actions = 5"), PROMPT), ("agent schema bad", agent('schema = { a = "nope" }'), PROMPT),
        ("agent with unknown field", agent("foo = 1"), PROMPT),
    ]:
        add(S("llm: " + label, s, extra=extra))
    for name in sorted(ws.AGENT_FORBIDDEN_BASH):
        add(S(f"llm: forbidden Bash({name}:*)", agent(f'tools = ["Bash({name}:*)"]'), extra=PROMPT))
    for name in sorted(ws.PROPOSE_FORBIDDEN_BASH):
        add(S(f"llm: Bash({name}:*) passes parse (refused only when proposed)", agent(f'tools = ["Bash({name}:*)"]'), extra=PROMPT))
    add(S("llm: forbidden Bash name with different case is a syntax error", agent('tools = ["Bash(Sh:*)"]'), extra=PROMPT))
    add(S("llm: forbidden names are only matched exactly (shx is fine)", agent('tools = ["Bash(shx:*)", "Bash(env2:*)"]'), extra=PROMPT))
    # schema errors through llm
    for label, sch in [
        ("bad field name", '{ "A" = "bool" }'), ("field name starts with digit", '{ "1a" = "bool" }'), ("unknown type", '{ a = "string" }'),
        ("type not text", "{ a = 5 }"), ("text:0", '{ a = "text:0" }'), ("text:8001", '{ a = "text:8001" }'), ("text:8000", '{ a = "text:8000" }'),
        ("text:123456 (6 digits)", '{ a = "text:123456" }'), ("text:Arabic digits parse as an int", '{ a = "text:\\u0661\\u0660" }'),
        ("text:00", '{ a = "text:00" }'), ("int:5 (limit ignored)", '{ a = "int:5" }'), ("bool?", '{ a = "bool?" }'), ("bool:3", '{ a = "bool:3" }'),
        ("number:2?", '{ a = "number:2?" }'), ("Text capital", '{ a = "Text" }'), ("text with trailing newline", '{ a = "text\\n" }'),
        ("text ? twice", '{ a = "text??" }'), ("list[text]:3", '{ a = "list[text]:3" }'), ("list[text:5]:3", '{ a = "list[text:5]:3" }'),
        ("list[text]:1000 (4 digits)", '{ a = "list[text]:1000" }'), ("list[text]:999", '{ a = "list[text]:999" }'), ("list[bool]:3", '{ a = "list[bool]:3" }'),
        ("list[text:12345]:3", '{ a = "list[text:12345]:3" }'), ("list[text:0]:3 (no limit check)", '{ a = "list[text:0]:3" }'), ("list[int:5]:3", '{ a = "list[int:5]:3" }'),
        ("list[text]", '{ a = "list[text]" }'), ("list[text]:0", '{ a = "list[text]:0" }'),
        ("enum[a|b]", '{ a = "enum[a|b]" }'), ("enum[a]", '{ a = "enum[a]" }'), ("enum[]", '{ a = "enum[]" }'), ("enum[a|]", '{ a = "enum[a|]" }'),
        ("enum with a dot", '{ a = "enum[a.b|c]" }'), ("enum with 21 values", '{ a = "enum[' + "|".join(f"v{i}" for i in range(21)) + ']" }'),
        ("enum with 20 values", '{ a = "enum[' + "|".join(f"v{i}" for i in range(20)) + ']" }'), ("enum with a 41-char value", '{ a = "enum[' + "a" * 41 + '|b]" }'),
        ("enum with spaces and dashes", '{ a = "enum[a b|c-d|e_f]?" }'), ("enum with a non-ASCII value", '{ a = "enum[caf\\u00e9|b]" }'),
        ("enum with duplicate values", '{ a = "enum[a|a]" }'), ("enum[a|b] trailing newline", '{ a = "enum[a|b]\\n" }'),
        ("outcomes empty list", "{ a = [] }"), ("outcomes with a number", "{ a = [1] }"), ("outcomes with 21 values", "{ a = [" + ", ".join(f'"v{i}"' for i in range(21)) + "] }"),
        ("outcomes with a 41-char value", '{ a = ["' + "a" * 41 + '"] }'), ("outcomes with newline", '{ a = ["a\\nb"] }'), ("outcomes with spaces stripped", '{ a = [" a ", "b"] }'),
        ("outcomes with non-ASCII", '{ a = ["gr\\u00fc\\u00dfe", "\\U0001F600"] }'), ("outcomes with an empty value", '{ a = [""] }'),
        ("outcomes with a pipe", '{ a = ["a|b"] }'), ("outcomes duplicates", '{ a = ["a", "a"] }'), ("a nested table as type", "{ a = { b = 1 } }"),
        ("a bool as type", "{ a = true }"),
    ]:
        add(S("schema: " + label, llm(schema=f"schema = {sch}"), extra=PROMPT))
    # adapter
    for label, s in [
        ("op missing", 'id = "ad"\ntype = "adapter"'), ("op with a template", adapter("{{item.op}}")), ("op without a dot", adapter("gmail")),
        ("op with upper case", adapter("Gmail.show")), ("op with a digit", adapter("gmail.show2")), ("op three parts", adapter("a.b.c")),
        ("op with a dash", adapter("a.b-c")), ("op with trailing newline", adapter("gmail.show\\n")), ("op not text", 'id = "ad"\ntype = "adapter"\nop = 5'),
        ("op 61 chars", adapter("a." + "b" * 59)), ("op with Arabic letters", adapter("gmail.\\u0633")), ("op empty", adapter("")),
        ("op for owner only: info.reveal", adapter("info.reveal")), ("op for owner only: wolt.order", adapter("wolt.order")),
        ("op for owner only: telegram.revoke", adapter("telegram.revoke")), ("op for owner only: igweb.like", adapter("igweb.like")),
        ("op for owner only: igapp.search", adapter("igapp.search")), ("op for owner only: firefox.read", adapter("firefox.read")),
        ("op for owner only: phone.notify", adapter("phone.notify")), ("op for owner only: device.stop", adapter("device.stop")),
        ("op for owner only: signin.test", adapter("signin.test")), ("op for owner only: approvals.list", adapter("approvals.list")),
        ("args a list", adapter(extra_lines="args = [1]")), ("timeout 0", adapter(extra_lines="timeout = 0")), ("timeout 901", adapter(extra_lines="timeout = 901")),
        ("with unknown field", adapter(extra_lines="run = 1")), ("op with a template in a longer name", adapter("a.{{x}}")),
    ]:
        add(S("adapter: " + label, s))
    # web
    for label, s in [
        ("url missing", 'id = "wb"\ntype = "web"'), ("url http", web(url="http://example.com/")), ("url with a template", web(url="https://example.com/{{item.x}}")),
        ("url with a space", web(url="https://example.com/a b")), ("url 499 chars", web(url="https://" + "a" * 491)), ("url 501 chars", web(url="https://" + "a" * 493)),
        ("url 3 chars after scheme", web(url="https://abc")), ("url a number", 'id = "wb"\ntype = "web"\nurl = 5'),
        ("url with NBSP", web(url="https://example.com/a\\u00a0b")), ("url with zero-width space", web(url="https://example.com/a\\u200bb")),
        ("url with a tab inside", web(url="https://example.com/a\\tb")), ("url with trailing newline", web(url="https://example.com/\\n")),
        ("url FTP", web(url="ftp://example.com/")),
        ("max_chars 99", web("max_chars = 99")), ("max_chars 200001", web("max_chars = 200001")), ("max_chars text", web('max_chars = "5000"')),
        ("timeout 4", web("timeout = 4")), ("timeout 121", web("timeout = 121")), ("unknown field", web("method = \"POST\"")),
    ]:
        add(S("web: " + label, s))
    # limits
    for label, tail in [("runs_per_day 0", "runs_per_day = 0"), ("runs_per_day 5001", "runs_per_day = 5001"), ("llm_calls_per_day -1", "llm_calls_per_day = -1"),
                        ("llm_calls_per_day 501", "llm_calls_per_day = 501"), ("actions_per_day 1001", "actions_per_day = 1001"), ("run_timeout 9", "run_timeout = 9"),
                        ("run_timeout 3601", "run_timeout = 3601"), ("run_timeout text", 'run_timeout = "300"'), ("run_timeout true", "run_timeout = true"),
                        ("unknown limit", "bogus = 1"), ("two unknown limits sorted", "zz = 1\naa = 2"), ("runs_per_day 0.5", "runs_per_day = 0.5"),
                        ("runs_per_day nan", "runs_per_day = nan"), ("runs_per_day -inf", "runs_per_day = -inf"), ("runs_per_day 4999.99 is cut to 4999", "runs_per_day = 4999.99"),
                        ("first bad limit in default order", "run_timeout = 1\nruns_per_day = 0")]:
        add(pc("limits " + label, doc(tail="\n[limits]\n" + tail + "\n")))
    add(pc("limits not a table", doc(top=TOP + "limits = 5\n")))
    add(pc("limits a list", doc(top=TOP + "limits = [1]\n")))
    # social shape
    soc = adapter("igweb.inbox", sid="soc")
    for label, steps, extra in [
        ("agent step beside a social read", (soc, agent()), PROMPT), ("web step beside a social read", (soc, web()), None),
        ("rich notify beside a social read", (soc, 'id = "n"\ntype = "notify"\ntext = "x"'), None),
        ("plain notify beside a social read", (soc, 'id = "n"\ntype = "notify"\ntext = "x"\nformat = "plain"'), None),
        ("other adapter beside a social read", (soc, adapter("gmail.show"), notify_md()), None),
        ("write adapter beside a social read", (soc, adapter("todoist.add"), notify_md()), None),
        ("script action op beside a social read", (soc, script('actions = [{ op = "gmail.search" }]'), notify_md()), PY),
        ("script declared social-write op is not for watchers at all", (script('actions = [{ op = "igweb.like" }]'),), PY),
        ("social read via adapter igapp.dm with a read adapter", (adapter("igapp.dm", sid="a"), adapter("igweb.dm", sid="b"), notify_md()), None),
        ("two violations: the first step in order is named", (soc, web(), agent()), PROMPT),
        ("agent step before the social read", (agent(), soc), PROMPT),
        ("structured AI beside a social read is fine", (soc, llm(), notify_md()), PROMPT),
    ]:
        add(S("social: " + label, *steps, extra=extra))
    # unused files
    add(S("unused files, sorted", NOTES, extra={"lib/b.py": "1", "lib/a.py": "1", "prompts/z.md": "1", "scripts/\u0041.py": "1"}))
    add(S("unused template", NOTES, extra={"templates/t.txt": "x"}))
    add(S("used and unused", script(), extra={"lib/m.py": "1", "lib/x.py": "1"}))
    add(S("a prompt used twice and a script used twice is fine", llm(sid="a"), llm(sid="b"), script(sid="c"), script(sid="d"),
          extra={**PROMPT, **PY, "scripts/s.py": "x"}))
    # order of checks
    add(pc("order: unknown field before name", doc(top='extra = 1\nname = "BAD"\ndescription = "d"\n')))
    add(pc("order: name before expected_name", doc(top='name = "BAD"\ndescription = "d"\n'), expected="x"))
    add(pc("order: description before uses before triggers", doc(top='name = "w"\ndescription = ""\nuses = [1]\n', trig=('type = "x"',))))
    add(pc("order: triggers before steps before limits", doc(trig=('type = "x"',), steps=('type = "x"',), tail="\n[limits]\nbogus = 1\n")))
    add(pc("order: steps before limits", doc(steps=('type = "x"',), tail="\n[limits]\nbogus = 1\n")))
    add(pc("order: limits before the social shape and unused files", doc(steps=(soc, web()), tail="\n[limits]\nbogus = 1\n")))
    add(pc("order: social shape before unused files", doc(steps=(soc, web())), {"lib/u.py": "1"}))
    return c


def _spec_result(spec: ws.Spec) -> dict:
    return {"name": spec.name, "description": spec.description, "triggers": spec.triggers, "steps": spec.steps,
            "limits": spec.limits, "uses": spec.uses, "hash": spec.hash, "social": spec.social,
            "trigger_identities": [ws.trigger_identity(t) for t in spec.triggers]}


def run_parse(inp: dict) -> dict:
    return _spec_result(ws.parse(dec_files(inp["files"]), inp.get("expected_name")))


family("watch_spec_parse", "parse(files, expected_name)", "src/ampi_tools/watch_spec.py:parse, check_snapshot, _trigger, _step, _declared_action, "
       "check_when, check_schema, _check_social_shape", note=(
           "output: the Spec (name, description, triggers, steps, limits, uses, hash, social) plus trigger_identities; a refused document has "
           "'error' = the first SpecError text. input.note is a label only. Floats stay floats (10.0 is written 10.0)."))(parse_inputs)(run_parse)


# ======================================================================================================= check_path

PATH_PROBES: list[Any] = [
    "watcher.toml", "lib/a.py", "scripts/a-b_c.d.py", "templates/t.txt", "prompts/p.md", "a", "_a", "0", "a/b/c/d", "a/b/c/d/e", "lib/a/b/c",
    "", "/", "/a", "a/", "a//b", "./a", "../a", "a/..", "a/../b", "..", ".", ".a", "a/.b", "a..b", "lib/a..b", "a.", "-a", "a-", "a b", "a\tb",
    "a\n", "a\n\n", "\na", "a\r\n", "a\r", "a\x00", "a\x00b", "a\\b", "lib\\a.py", "a:b", "a*b", "a?b", "C:/a", "\u00e9", "lib/\u00e9.py", "a\u0301",
    "e\u0301", "\u0661", "a\u0661", "lib/\u0663.py", "\uff41", "a\u200b", "a\u200f", "\u202ea", "a\u202e", "\ufeffa", "a\u2028", "a\u0085", "a\u00a0",
    "a\u3000", "\U0001F600", "lib/\U0001F600.py", "a" * 64, "a" * 65, "/".join(["a" * 64] * 4), "/".join(["a" * 64] * 3 + ["a" * 65]), "lib/" + "a" * 65,
    "a/b/c/d/e/f", "CON", "lib/CON.py", "a.py ", " a.py", "a\u00a0", "\u0130", "A/B", "scripts", "scripts/", "watcher.toml/x", "lib/.", "lib/a./b",
    5, 1.5, True, None, [], ["a"], {}, {"a": 1}, [1, 2],
]


def check_path_inputs() -> list:
    return [{"p": p} for p in PATH_PROBES]


def run_check_path(inp: dict) -> Any:
    return ws.check_path(inp["p"])


family("watch_spec_check_path", "check_path(p)", "src/ampi_tools/watch_spec.py:check_path, PATH_RE",
       note="error text embeds repr(p): a port must reproduce Python's repr for str (quote choice, \\x/\\u escapes by isprintable) and for numbers, "
            "None, True, lists and dicts")(check_path_inputs)(run_check_path)


# =================================================================================================== check_snapshot

def snapshot_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append

    def cs(label: str, files: Any) -> None:
        add({"note": label, "files": enc_files(files) if isinstance(files, dict) else files})
    ok = {"watcher.toml": "x"}
    cs("watcher.toml only", ok)
    cs("not a dict (null)", None)
    cs("not a dict (list)", ["watcher.toml"])
    cs("not a dict (text)", "watcher.toml")
    cs("empty", {})
    cs("without watcher.toml", {"lib/a.py": "x"})
    cs("all four folders", {**ok, "scripts/a.py": "1", "prompts/p.md": "1", "templates/t": "1", "lib/l.py": "1"})
    cs("60 files", {**ok, **{f"lib/f{i}.py": "1" for i in range(59)}})
    cs("61 files", {**ok, **{f"lib/f{i}.py": "1" for i in range(60)}})
    cs("a folder not allowed", {**ok, "docs/a.md": "1"})
    cs("folder name as a prefix of an allowed one", {**ok, "libs/a.py": "1"})
    cs("file named exactly like an allowed folder", {**ok, "lib": "1"})
    cs("watcher.toml in a folder", {**ok, "lib/watcher.toml": "1"})
    cs("watcher.toml as a directory", {**ok, "watcher.toml/a": "1"})
    cs("Watcher.toml capitalised", {"Watcher.toml": "x"})
    cs("bad path first, folder second", {**ok, "a b": "1", "docs/a": "1"})
    cs("folder first, bad path second", {**ok, "docs/a": "1", "a b": "1"})
    cs("exactly 256 KB", {**ok, "lib/a.py": fill("a", ws.MAX_FILE)})
    cs("256 KB + 1", {**ok, "lib/a.py": fill("a", ws.MAX_FILE + 1)})
    cs("256 KB counted in bytes, not characters (2-byte chars)", {**ok, "lib/a.py": fill("\u00e9", ws.MAX_FILE // 2 + 1)})
    cs("128K two-byte chars = exactly 256 KB", {**ok, "lib/a.py": fill("\u00e9", ws.MAX_FILE // 2)})
    cs("not UTF-8: 0xff", {**ok, "lib/a.py": {"b64": "/w=="}})
    cs("not UTF-8: truncated sequence", {**ok, "lib/a.py": {"b64": "wA=="}})
    cs("not UTF-8: overlong NUL (c0 80)", {**ok, "lib/a.py": {"b64": "wIA="}})
    cs("not UTF-8: surrogate half (ed a0 80)", {**ok, "lib/a.py": {"b64": "7aCA"}})
    cs("not UTF-8: above U+10FFFF (f4 90 80 80)", {**ok, "lib/a.py": {"b64": "9JCAgA=="}})
    cs("UTF-8: U+10FFFF (f4 8f bf bf)", {**ok, "lib/a.py": {"b64": "9I+/vw=="}})
    cs("UTF-8: BOM is fine for a lib file", {**ok, "lib/a.py": {"b64": "77u/eA=="}})
    cs("UTF-8: NUL byte", {**ok, "lib/a.py": {"b64": "AA=="}})
    cs("UTF-8: noncharacter U+FFFE", {**ok, "lib/a.py": "\ufffe"})
    cs("empty file", {**ok, "lib/a.py": ""})
    cs("value a number", {**ok, "lib/a.py": 5})
    cs("value null", {**ok, "lib/a.py": None})
    cs("value a list", {**ok, "lib/a.py": [1]})
    cs("value a string 'x' (str is not bytes in Python; here the encoder makes bytes)", {**ok, "lib/a.py": "x"})
    cs("total exactly 2 MB: eight 256 KB files", {"watcher.toml": "", **{f"lib/f{i}.py": fill("a", ws.MAX_FILE) for i in range(8)}})
    cs("total 2 MB + 1", {"watcher.toml": "x", **{f"lib/f{i}.py": fill("a", ws.MAX_FILE) for i in range(8)}})
    cs("total over 2 MB with 9 big files", {**ok, **{f"lib/f{i}.py": fill("a", ws.MAX_FILE) for i in range(9)}})
    cs("one oversize file named before a bad total", {**ok, "lib/a.py": fill("a", ws.MAX_FILE + 1), "lib/b b": "1"})
    cs("a bad name in the middle", {**ok, "lib/a.py": "1", "lib/b b": "1", "lib/c.py": {"b64": "/w=="}})
    cs("a non-UTF-8 file before an oversize one", {**ok, "lib/a.py": {"b64": "/w=="}, "lib/b.py": fill("a", ws.MAX_FILE + 1)})
    return c


def run_check_snapshot(inp: dict) -> Any:
    ws.check_snapshot(dec_files(inp["files"]))
    return None


family("watch_spec_check_snapshot", "check_snapshot(files)", "src/ampi_tools/watch_spec.py:check_snapshot",
       note="output null = accepted; the checks run in dict order for each file (name, folder, size, UTF-8), the total last. "
            "Values that are numbers or null stand for non-bytes values.")(snapshot_inputs)(run_check_snapshot)


# ================================================================================================== snapshot hash

def snapshot_hash_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append

    def h(label: str, files: dict) -> None:
        add({"note": label, "files": enc_files(files)})
    h("empty", {})
    h("one empty file", {"watcher.toml": ""})
    h("a typical snapshot", {"watcher.toml": 'name = "x"\n', "lib/m.py": "print()\n", "prompts/p.md": "Do it.\n", "templates/t.txt": "{{item.x}}"})
    h("insertion order does not matter (a)", {"a": "1", "b": "2", "c": "3"})
    h("insertion order does not matter (b)", {"c": "3", "a": "1", "b": "2"})
    h("sorted by code point: upper case, underscore, lower case, digits", {"b": "1", "B": "2", "_": "3", "a": "4", "0": "5", "~": "6"})
    h("sorted by UTF-8 bytes = code points: U+FF5E before U+1F600 (UTF-16 order differs)", {"lib/\uff5e.py": "1", "lib/\U0001F600.py": "2"})
    h("sorted by UTF-8 bytes: \u00e9 after z", {"lib/z": "1", "lib/\u00e9": "2", "lib/e": "3"})
    h("slash sorts before dot-less names (a/b vs a.b vs a-b)", {"a/b": "1", "a.b": "2", "a-b": "3", "a_b": "4", "a0": "5"})
    h("prefix sorts first (a, a/b, a/b/c)", {"a/b/c": "1", "a": "2", "a/b": "3"})
    h("NUL in a path (path + NUL separator)", {"lib/x\x00y": "nul in name", "lib/x": "y"})
    h("a path that looks like the separator", {"a": "", "a\x00" + "0" * 64 + "\nb": ""})
    h("path with an embedded newline", {"a\nb": "1", "a": "2"})
    h("every byte value", {"a": {"b64": base64.b64encode(bytes(range(256))).decode()}})
    h("invalid UTF-8 content hashes as bytes", {"a": {"b64": "/+8="}})
    h("CRLF and LF differ", {"a": "x\r\ny\r\n", "b": "x\ny\n"})
    h("non-ASCII content and path", {"lib/gr\u00fc\u00dfe.py": "caf\u00e9 \U0001F600 e\u0301"})
    h("NFC vs NFD paths are different", {"lib/\u00e9.py": "1", "lib/e\u0301.py": "1"})
    h("lone surrogate code points cannot be in a path here, but U+FFFD can", {"lib/\ufffd.py": "x"})
    h("a 256 KB file", {"lib/a.py": fill("a", ws.MAX_FILE)})
    h("a 1 MB file", {"lib/a.py": fill("0123456789abcdef", 65536)})
    h("many small files", {f"lib/f{i:03d}.py": str(i) for i in range(60)})
    h("same content, two names", {"a": "same", "b": "same"})
    h("empty path", {"": "x"})
    return c


def run_snapshot_hash(inp: dict) -> str:
    return ws.snapshot_hash(dec_files(inp["files"]))


family("watch_spec_snapshot_hash", "snapshot_hash(files)", "src/ampi_tools/watch_spec.py:snapshot_hash",
       note="sha256 over, for each path in Python's sorted order (code points), path UTF-8 + NUL + hex sha256(content) + LF. "
            "Unlike snapshot_hash.json this file adds the size limits (fill), separators in paths and ordering traps. A path that cannot be "
            "encoded (a lone surrogate) raises UnicodeEncodeError in Python and is not in the vectors")(snapshot_hash_inputs)(run_snapshot_hash)


# ============================================================================================== trigger identity

TRIGGER_PROBES: list[Any] = [
    {"type": "manual"}, {"type": "manual", "batch": True, "ttl_minutes": 5.0, "extra": 1},
    {"type": "time.every", "minutes": 15.0}, {"type": "time.every", "minutes": 1.0, "latest_only": False},
    {"type": "time.at", "at": ["08:00"], "days": ["mon", "tue"]}, {"type": "time.at", "days": ["mon", "tue"], "at": ["08:00"]},
    {"type": "time.at", "at": ["08:00", "09:00"], "days": ["mon"]}, {"type": "time.at", "at": ["09:00", "08:00"], "days": ["mon"]},
    {"type": "time.at", "at": [], "days": []}, {"type": "time.at", "at": ["0\u0663:00"], "days": ["sat"]},
    {"type": "time.at"}, {"type": "time.at", "at": ["08:00"]}, {"type": "time.at", "days": ["mon"]},
    {"type": "gmail.new", "query": "in:inbox"}, {"type": "gmail.new", "query": "in:inbox", "every_minutes": 99.0},
    {"type": "gmail.new", "query": "caf\u00e9 \u00fc \u00df"}, {"type": "gmail.new", "query": "\U0001F600"}, {"type": "gmail.new", "query": "e\u0301"},
    {"type": "gmail.new", "query": "\u00e9"}, {"type": "gmail.new", "query": "a\u202eb\u200fc"}, {"type": "gmail.new", "query": "a\x00b"},
    {"type": "gmail.new", "query": "a\nb\tc\r"}, {"type": "gmail.new", "query": "quote\" backslash\\ slash/ \u2028\u2029 \u007f \u0080 \ud7ff \uffff"},
    {"type": "gmail.new", "query": "<>&'"}, {"type": "gmail.new", "query": ""}, {"type": "gmail.new", "query": "x" * 5000},
    {"type": "gmail.new", "query": "\U00010000\U0010ffff"}, {"type": "gmail.new"},
    {"type": "gmail.new", "query": None}, {"type": "gmail.new", "query": 5}, {"type": "gmail.new", "query": 5.0}, {"type": "gmail.new", "query": 1e22},
    {"type": "gmail.new", "query": 1e-7}, {"type": "gmail.new", "query": 0.1}, {"type": "gmail.new", "query": 123456789012345678901234567890},
    {"type": "gmail.new", "query": True}, {"type": "gmail.new", "query": [1, "a", None]}, {"type": "gmail.new", "query": {"b": 1, "a": 2}},
    {"type": "gmail.new", "query": {"k\u00e9y": "v\u00e9"}}, {"type": "gmail.new", "query": -0.0}, {"type": "gmail.new", "query": 1.0},
    {"type": "gmail.new", "query": 100000000000000000000.0}, {"type": "gmail.new", "query": 1.5e300},
    {"type": "todoist.new", "filter": "today | overdue"}, {"type": "todoist.new", "filter": ["a", "b"]}, {"type": "todoist.new", "query": "x"},
    {"type": "telegram.new", "chat": -1001234567890}, {"type": "telegram.new", "chat": "-1001234567890"}, {"type": "telegram.new", "chat": "@x"},
    {"type": "youtube.new", "channels": ["UCa", "UCb"]}, {"type": "youtube.new", "channels": ["UCb", "UCa"]}, {"type": "youtube.new", "channels": "UCa"},
    {"type": "device.notification", "app": "com.wolt.android"}, {"type": "web.change", "url": "https://example.com/?q=\u00e4\U0001F600", "ignore": ["a"]},
    {"type": "web.change", "url": "https://example.com/", "ignore": ["b"]}, {"type": "threads.reply"}, {"type": "threads.reply", "every_minutes": 11.0},
    {"type": "instagram.comment"}, {"type": "time.every"}, {"type": "unknown"}, {}, {"query": "x"}, {"type": None}, {"type": 5}, {"type": ["manual"]},
    {"type": "Manual"}, {"type": "gmail.new ", "query": "x"}, {"type": "manual", "at": ["08:00"]},
]


def trigger_inputs() -> list:
    return [{"t": t} for t in TRIGGER_PROBES]


def run_trigger_identity(inp: dict) -> str:
    return ws.trigger_identity(inp["t"])


family("watch_spec_trigger_identity", "trigger_identity(t)", "src/ampi_tools/watch_spec.py:trigger_identity, TRIGGERS",
       note="sha256 of json.dumps(ident, sort_keys=True) (default separators, ensure_ascii) cut to 16 hex; source values of any JSON type are "
            "serialised as Python does (floats via repr: 1e22 is 1e+22, 1.0 stays 1.0, -0.0 stays -0.0); a trigger missing its source field or "
            "with an unknown type raises KeyError, an unhashable type raises TypeError")(trigger_inputs)(run_trigger_identity)


# ===================================================================================================== render etc.

CTX = {
    "item": {"id": "m1", "text": "caf\u00e9 \U0001F600", "n": 3, "f": 2.5, "big": 12345678901234567890, "tiny": 1e-7, "huge": 1e22, "whole": 3.0,
             "yes": True, "no": False, "none": None, "empty": "", "zero": 0, "list": [1, "two", None, 3.5], "dict": {"b": 1, "a": "x\u00e9"},
             "nested": {"a": {"b": {"c": "deep"}}}, "tmpl": "{{item.text}}", "items": [{"name": "first"}, {"name": "second"}], "e\u00e9": "x",
             "a-b": "dash", "a_b": "under", "0": "zero-key", "emptylist": [], "emptydict": {}, "str_num": "5", "ws": "  padded\n"},
    "steps": {"a": {"text": "step a text", "n": 1, "list": ["x", "y"], "ok": True}, "b": {"text": "step b"}},
    "run": {"id": "20260101-000000-abcdef", "test": False},
    "watcher": {"name": "w"},
}


CONTEXTS = {"default": CTX}


def ctx_of(c: Any) -> Any:
    """A case's context: the name of one in the file's 'contexts' header, or the context itself."""
    return CONTEXTS[c] if isinstance(c, str) else c


def render_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    CTX = "default"  # noqa: N806 - the cases name the shared context; the table is in the file header

    def r(value: Any) -> None:
        add({"fn": "render", "value": value, "ctx": CTX})
    for v in ["plain", "", "{{item.id}}", "{{ item.id }}", "{{\titem.id\n}}", " {{item.id}} ", "\n{{item.id}}\n", "{{item.id}}\n", "x{{item.id}}y", "{{item.id}}{{item.id}}",
              "{{item.text}}", "{{item.n}}", "{{item.f}}", "{{item.big}}", "{{item.tiny}}", "{{item.huge}}", "{{item.whole}}", "{{item.yes}}", "{{item.no}}", "{{item.none}}",
              "{{item.missing}}", "{{item.empty}}", "{{item.zero}}", "{{item.list}}", "{{item.dict}}", "{{item.nested}}", "{{item.nested.a.b.c}}", "{{item.nested.a.b.c.d}}",
              "{{item.items.0.name}}", "{{item.items.1.name}}", "{{item.items.2.name}}", "{{item.list.0}}", "{{item.list.2}}", "{{item.list.3}}", "{{item.list.9}}", "{{item.list.00}}",
              "{{item.list.-1}}", "{{item.list.\u0661}}", "{{item.e\u00e9}}", "{{item.a-b}}", "{{item.a_b}}", "{{item.0}}", "{{item.emptylist}}", "{{item.emptydict}}",
              "{{item.str_num}}", "{{item.ws}}", "x {{item.ws}} y", "{{item.tmpl}}", "x {{item.tmpl}}", "{{steps.a.text}}", "{{steps.a.list}}", "{{steps.a.ok}}", "{{steps.c.text}}",
              "{{run.id}}", "{{watcher.name}}", "{{watcher}}", "{{item}}", "{{steps}}", "{{run}}", "{{steps.a}}", "{{other.x}}", "{{ITEM.id}}", "{{item.}}", "{{item..id}}", "{{.item}}",
              "{{item.id", "item.id}}", "{ {item.id} }", "{{{item.id}}}", "{{{{item.id}}}}", "{{item.id}}}", "{{{item.id}}", "{{ item . id }}", "{{item.id }} {{ item.id}}",
              "{{item.a.b.c.d.e.f.g}}", "{{item.nested.a.b.c.d.e.f}}", "{{item." + "a" * 40 + "}}", "{{item." + "a" * 41 + "}}", "{{item.\u00e9}}", "{{item.a b}}", "{{item.a\u200bb}}",
              "{{item.id}}\u202e", "\u200f{{item.id}}", "{{item.id}}\x00", "{{item.id\x00}}", "{{item.id}}\u2028", "\u2028{{item.id}}", "{{item.id}}\u00a0", "\u00a0{{item.id}}",
              "\u3000{{item.id}}\u3000", "\ufeff{{item.id}}", "{{\u00a0item.id\u00a0}}", "{{\u2003item.id}}", "{{\vitem.id}}", "{{\fitem.id}}", "{{\x1citem.id}}", "{{\x85item.id}}",
              "{{item.id}}" * 50, "x" * 10000, "{{item.id}}" + "y" * 10000, "$1 \\1 \\g<0> {{item.id}}", "%s {0} ${item.id} {{item.id}}", "{{item.text}}{{item.n}}{{item.f}}",
              "a{{item.dict}}b{{item.list}}c", "{{item.yes}}/{{item.no}}", "{{item.whole}} {{item.f}} {{item.big}}", "caf\u00e9 {{item.text}} \U0001F600",
              "{{steps.a.n}}{{steps.b.text}}", "{{item.nested.a}}", "{{item.dict}}\n", "{{item.list}} {{item.list}}"]:
        r(v)
    for v in [["{{item.id}}", "x {{item.id}}", {"k": "{{item.n}}"}], {"{{item.id}}": "{{item.id}}", "b": ["{{item.list}}"]}, [], {}, 5, 1.5, True, None, [1, 2.5, None, False],
              {"a": {"b": ["{{item.items.0.name}}", 3]}}, "{{item.list}}", ["{{item.list}}", "{{item.list}} "], {"x": "{{item.dict}}"}, ["{{item.missing}}", "y{{item.missing}}"]]:
        r(v)
    # lookup, directly
    for p in ["item", "item.id", "item.list.1", "item.list.1.x", "item.dict.a", "item.dict.a.b", "item.none", "item.none.x", "item.zero", "item.no", "item.empty",
              "item.list.99", "item.list.\u0661", "item.list.\u00b2", "item.list.1\u00b2", "steps.a.list.0", "", ".", "item.", ".item", "item..id", "nope",
              "item.nested.a.b.c.d", "item.str_num.x", "item.items.0", "item.items.0.name.x", "item.0", "item.emptylist.0", "item.big", "item.whole"]:
        add({"fn": "lookup", "path": p, "ctx": CTX})
    add({"fn": "lookup", "path": "a.b", "ctx": {"a": [{"b": 1}]}})
    add({"fn": "lookup", "path": "a.0.b", "ctx": {"a": [{"b": 1}]}})
    add({"fn": "lookup", "path": "a.0", "ctx": {"a": [5]}})
    add({"fn": "lookup", "path": "a.0", "ctx": {"a": "text"}})
    add({"fn": "lookup", "path": "a.0", "ctx": {"a": {"0": "key"}}})
    add({"fn": "lookup", "path": "a", "ctx": {}})
    # refs_in / has_template
    for v in ["", "x", "{{item.id}}", "{{item.id}} {{steps.a.text}} {{run.id}} {{watcher.name}}", "{{ item.id }}", "{{nope.x}}", "{{item.id", ["{{item.a}}", {"k": "{{steps.b.c}}"}],
              {"k": "{{item.a}}", "{{item.key}}": 1}, 5, None, True, {"a": [{"b": ["{{item.deep}}"]}]}, "{{item.a.b.c.d.e.f.g}}", "{{item.a.b.c.d.e.f}}", "{{item.\u0661}}",
              "{{item.a}}\n{{item.b}}", "{{item.id}}{{item.id}}", "{{{{item.x}}}}", "{{steps}}", "{{item}}", "{{ item.x\n}}"]:
        add({"fn": "refs_in", "value": v})
        add({"fn": "has_template", "value": v})
    # whole-reference detection, spelled out
    for v in ["{{item.list}}", " {{item.list}} ", "\n{{item.list}}\n", "{{item.list}}x", "x{{item.list}}", "{{item.list}}{{item.list}}", "{{item.list}}\u00a0", "\u00a0{{item.list}}",
              "{{item.list}}\u2028", "{{item.list}}\u200b"]:
        add({"fn": "render", "value": v, "ctx": CTX})
    return c


def run_render(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "render":
        return ws.render(inp["value"], ctx_of(inp["ctx"]))
    if fn == "lookup":
        return ws.lookup(ctx_of(inp["ctx"]), inp["path"])
    if fn == "refs_in":
        return ws.refs_in(inp["value"])
    if fn == "has_template":
        return ws.has_template(inp["value"])
    raise ValueError(fn)


family("watch_spec_render", "render(value, ctx); lookup(ctx, path); refs_in(value); has_template(value)",
       "src/ampi_tools/watch_spec.py:render, lookup, _as_text, refs_in, has_template, REF_RE, WHOLE_REF_RE",
       note="render: a string that is exactly one reference keeps the value's type (deep copy; a missing value gives null), otherwise each reference "
            "is replaced by its text (null is '', bool is yes/no, float uses {:g}, int str(), list/dict json.dumps(ensure_ascii=False) default separators). "
            "\\s in the whole-reference and whitespace-inside-braces parts is Unicode whitespace; \\{ \\} must be ASCII; segments are [A-Za-z0-9_-]{1,40}; "
            "keys are never templated; text a reference brings in is not searched again. ctx 'default' is header.contexts.default",
       header={"contexts": CONTEXTS})(render_inputs)(run_render)


# ================================================================================================================ output

def _sch(*fields: Any) -> list:
    return list(fields)


def output_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    schema_all = {"t": "text:5", "tt": "text", "n": "int", "f": "number", "b": "bool", "e": "enum[a|b c]", "o": ["x", "y z"], "l": "list[text:3]:2", "li": "list[int]:3",
                  "ln": "list[number]:2?", "opt": "text:4?", "optb": "bool?", "opte": "enum[p|q]?"}
    good = {"t": "abcdefgh", "tt": "x", "n": 3, "f": 2.5, "b": True, "e": "b c", "o": "y z", "l": ["abcd", "e\u0301fg", "h"], "li": [1, 2, 3, 4], "ln": [1, 2.5, 3], "opt": None, "optb": None}
    add({"fn": "check_output", "schema": schema_all, "data": good})
    for label, mut in [
        ("not an object", None), ("list", [1]), ("string", "x"), ("number", 5), ("true", True), ("null", None),
    ]:
        add({"fn": "check_output", "schema": {"a": "text"}, "data": mut, "note": label})
    for k, v in [("t", None), ("t", 5), ("t", True), ("t", ["a"]), ("t", "\U0001F600" * 9), ("t", ""), ("n", 1.0), ("n", True), ("n", "1"), ("n", 10 ** 30), ("n", -5), ("f", True),
                 ("f", "1"), ("f", 3), ("f", 1e300), ("f", 1.0), ("b", 1), ("b", "true"), ("b", None), ("e", "c"), ("e", "B C"), ("e", 1), ("e", ["a"]), ("e", None), ("o", "z"),
                 ("o", "x "), ("l", "abc"), ("l", [1]), ("l", ["a", "b", "c"]), ("l", []), ("l", [None]), ("li", [1.5]), ("li", [True]), ("li", ["1"]), ("li", None),
                 ("ln", [True]), ("ln", ["x"]), ("ln", None), ("ln", 5), ("opt", "toolong"), ("opt", 5), ("optb", True), ("opte", "q"), ("opte", "r"), ("opte", [])]:
        d = dict(good)
        d[k] = v
        add({"fn": "check_output", "schema": schema_all, "data": d, "note": f"{k} = {json.dumps(v)[:30]}"})
    d = dict(good)
    del d["t"]
    add({"fn": "check_output", "schema": schema_all, "data": d, "note": "missing required t"})
    d = dict(good)
    for k in ("opt", "optb", "opte", "ln"):
        d.pop(k, None)
    add({"fn": "check_output", "schema": schema_all, "data": d, "note": "optional fields missing"})
    add({"fn": "check_output", "schema": schema_all, "data": {**good, "extra": 1, "more": [1]}, "note": "extra fields dropped"})
    add({"fn": "check_output", "schema": {"a": "text", "b": "text"}, "data": {"b": 1, "a": 1}, "note": "first failing field in schema order"})
    add({"fn": "check_output", "schema": {"a": "int", "b": "int"}, "data": {"b": "x"}, "note": "missing field is named before the bad one"})
    add({"fn": "check_output", "schema": {"a": ["x", "y"]}, "data": {"a": "y"}, "note": "outcomes list"})
    add({"fn": "check_output", "schema": {"a": ["x", "y"]}, "data": {"a": "z"}, "note": "outcomes list wrong"})
    add({"fn": "check_output", "schema": {"a": ["gr\u00fc\u00dfe", "\U0001F600"]}, "data": {"a": "z"}, "note": "outcomes listed with ensure_ascii off in text only"})
    add({"fn": "check_output", "schema": {"a": "text:3"}, "data": {"a": "e\u0301e\u0301"}, "note": "text cut counts code points"})
    add({"fn": "check_output", "schema": {"a": "text:2"}, "data": {"a": "\U0001F600\U0001F601\U0001F602"}, "note": "text cut counts code points (astral)"})
    add({"fn": "check_output", "schema": {"a": "text:2000"}, "data": {"a": "x" * 2500}, "note": "default text limit"})
    add({"fn": "check_output", "schema": {"a": "text:8000"}, "data": {"a": "x" * 9000}, "note": "max text limit"})
    add({"fn": "check_output", "schema": {"a": "list[text:2]:2"}, "data": {"a": ["abc", "def", "ghi"]}, "note": "list cut to count, items cut to limit"})
    add({"fn": "check_output", "schema": {"a": "list[text]:3"}, "data": {"a": ["x" * 400]}, "note": "list item default limit 300"})
    add({"fn": "check_output", "schema": {"a": "list[text]:2"}, "data": {"a": ["a", "b", 5]}, "note": "a third bad item beyond the count is not looked at"})
    add({"fn": "check_output", "schema": {"a": "list[int]:2"}, "data": {"a": [1, 2, "x"]}, "note": "bad item beyond the count is dropped before it is checked"})
    add({"fn": "check_output", "schema": {"a": "list[int]:2"}, "data": {"a": [1, "x"]}, "note": "bad item within the count"})
    add({"fn": "check_output", "schema": {"a": "int"}, "data": {"a": 12345678901234567890123}, "note": "huge int"})
    add({"fn": "check_output", "schema": {"a": "number"}, "data": {"a": 12345678901234567890123}, "note": "huge int as number stays an int"})
    add({"fn": "check_output", "schema": {"a": "number"}, "data": {"a": -0.0}, "note": "negative zero"})
    add({"fn": "check_output", "schema": {"a": "number"}, "data": {"a": 1e-320}, "note": "subnormal float"})
    add({"fn": "check_output", "schema": {"a": "text:3?"}, "data": {"a": ""}, "note": "empty text is a value, not missing"})
    add({"fn": "check_output", "schema": {"a": "text:3?"}, "data": {"a": None}, "note": "null for optional"})
    add({"fn": "check_output", "schema": {"a": "bool"}, "data": {"a": False}, "note": "false is not missing"})
    add({"fn": "check_output", "schema": {"a": "int"}, "data": {"a": 0}, "note": "zero is not missing"})
    add({"fn": "check_output", "schema": {"a": "enum[a|b]?"}, "data": {"a": None}, "note": "enum optional null"})
    # check_schema, alone: output is the checked schema
    for label, s in [
        ("empty", {}), ("not a table", [1]), ("text", "text"), ("null", None), ("21 fields", {f"f{i}": "bool" for i in range(21)}), ("20 fields", {f"f{i}": "bool" for i in range(20)}),
        ("bad field name", {"A": "bool"}), ("field name 33 chars", {"a" * 33: "bool"}), ("field name 32 chars", {"a" * 32: "bool"}), ("field name with dash", {"a-b": "bool"}),
        ("field name with trailing newline", {"a\n": "bool"}), ("field name starts with underscore", {"_a": "bool"}), ("field name non-ASCII", {"caf\u00e9": "bool"}),
        ("type number", {"a": 5}), ("type null", {"a": None}), ("type bool", {"a": True}), ("type table", {"a": {}}),
        ("text", {"a": "text"}), ("text:1", {"a": "text:1"}), ("text:8000", {"a": "text:8000"}), ("text:8001", {"a": "text:8001"}), ("text:0", {"a": "text:0"}),
        ("text:99999", {"a": "text:99999"}), ("text:100000", {"a": "text:100000"}), ("text:05", {"a": "text:05"}), ("text:\u0665 (Arabic five)", {"a": "text:\u0665"}),
        ("text:\uff15 (fullwidth five)", {"a": "text:\uff15"}), ("text:5?", {"a": "text:5?"}), ("int?", {"a": "int?"}), ("int:3", {"a": "int:3"}), ("number:3?", {"a": "number:3?"}),
        ("bool:9", {"a": "bool:9"}), ("text:", {"a": "text:"}), ("text :5", {"a": "text :5"}), (" text", {"a": " text"}), ("TEXT", {"a": "TEXT"}), ("text\\n", {"a": "text\n"}),
        ("list[text]:2", {"a": "list[text]:2"}), ("list[text:5]:2?", {"a": "list[text:5]:2?"}), ("list[int:7]:999", {"a": "list[int:7]:999"}), ("list[number]:0", {"a": "list[number]:0"}),
        ("list[text:0]:1", {"a": "list[text:0]:1"}), ("list[text:99999]:1", {"a": "list[text:99999]:1"}), ("list[bool]:1", {"a": "list[bool]:1"}), ("list[text]:1000", {"a": "list[text]:1000"}),
        ("list[text]", {"a": "list[text]"}), ("list[text]:", {"a": "list[text]:"}), ("list[text]:\u0663", {"a": "list[text]:\u0663"}), ("list[text]:3??", {"a": "list[text]:3??"}),
        ("enum[a]", {"a": "enum[a]"}), ("enum[a|b|c]?", {"a": "enum[a|b|c]?"}), ("enum[ a | b ]", {"a": "enum[ a | b ]"}), ("enum[a-b|c d|e_f|1]", {"a": "enum[a-b|c d|e_f|1]"}),
        ("enum[a||b]", {"a": "enum[a||b]"}), ("enum[]", {"a": "enum[]"}), ("enum[a.b]", {"a": "enum[a.b]"}), ("enum[\u00e9]", {"a": "enum[\u00e9]"}), ("enum[a|b]\\n", {"a": "enum[a|b]\n"}),
        ("enum[" + "x" * 40 + "]", {"a": "enum[" + "x" * 40 + "]"}), ("enum[" + "x" * 41 + "]", {"a": "enum[" + "x" * 41 + "]"}),
        ("enum 20 values", {"a": "enum[" + "|".join("v" * (i + 1) for i in range(20)) + "]"}), ("enum 21 values", {"a": "enum[" + "|".join("v" * (i + 1) for i in range(21)) + "]"}),
        ("outcomes", {"a": ["x", "y"]}), ("outcomes empty", {"a": []}), ("outcomes padded", {"a": [" x ", "y "]}), ("outcomes mixed", {"a": ["x", 1]}), ("outcomes empty text", {"a": [""]}),
        ("outcomes 20", {"a": [f"v{i}" for i in range(20)]}), ("outcomes 21", {"a": [f"v{i}" for i in range(21)]}), ("outcomes 40 chars", {"a": ["x" * 40]}), ("outcomes 41 chars", {"a": ["x" * 41]}),
        ("outcomes with NUL", {"a": ["x\x00"]}), ("outcomes with RTL", {"a": ["x\u200f"]}), ("outcomes with pipe", {"a": ["x|y"]}), ("outcomes non-ASCII", {"a": ["caf\u00e9", "\U0001F600"]}),
        ("outcomes duplicates", {"a": ["x", "x"]}), ("outcomes with U+2028", {"a": ["x\u2028y"]}), ("outcomes with CR", {"a": ["x\ry"]}),
    ]:
        add({"fn": "check_schema", "schema": s, "note": label})
    # schema_prompt over checked schemas
    for s in [schema_all, {"a": ["gr\u00fc\u00dfe", "\U0001F600", "q\"uote", "back\\slash", "new\u2028line"]}, {"a": "text:7?"}, {"a": "list[int]:4?"}, {"a": "enum[a|b]?", "b": "bool"}]:
        add({"fn": "schema_prompt", "schema": s})
    # json_from_text (the agent's answer) and json_schema_for
    for t in ['{"a": 1}', ' {"a": 1} ', 'text {"a": 1} text', '```json\n{"a": 1}\n```', '```\n{"a": 1}\n```', 'before ```json {"a": "x"} ``` after', 'no json here', '', '{', '}{', '{}',
              '{"a": {"b": 1}}', 'a {"a": 1} b {"b": 2} c', '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```', '{"a": 1} trailing }', '{"a": [1, 2,]}', '[1, 2]',
              '{"a": "\u00e9\\u00e9\\ud83d\\ude00"}', '{"a": 1}\n\n\n', '\ufeff{"a": 1}', '\u00a0{"a": 1}\u00a0', '```JSON\n{"a": 1}\n```', '```json\r\n{"a": 1}\r\n```',
              '{"a": 1, "a": 2}', '{"a": -0}', '{"a": 12345678901234567890123456}', '{"a": "x"}\x00', '{"a": "line\\nbreak"}', '{"a": "bad\nraw newline"}',
              'Here: {"x": {"y": "}"}}', '{"x": "}"} }', '```json\n{"a": 1}', '{"a": 1}\n```', '`{"a": 1}`', '```{"a":1}```', '```json{"a":1}```', '``` json\n{"a":1}\n```',
              '\u2028{"a": 1}', '{"a": 1}\u2029', '\ufeff', '  ', '{"a":\u00a01}']:
        add({"fn": "json_from_text", "text": t})
    for s in [schema_all, {"a": ["x"]}, {"a": "bool?"}]:
        add({"fn": "json_schema_for", "schema": s})
    return c


def run_output(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "check_schema":
        return ws.check_schema(inp["schema"], "S")
    if fn == "check_output":
        return ws.check_output(ws.check_schema(inp["schema"], "S"), inp["data"])
    if fn == "schema_prompt":
        return ws.schema_prompt(ws.check_schema(inp["schema"], "S"))
    if fn == "json_from_text":
        try:
            return {"ok": bridge_pipeline._json_from_text(inp["text"])}
        except ValueError as e:  # includes json.JSONDecodeError
            return {"value_error": type(e).__name__, "message": str(e)}
    if fn == "json_schema_for":
        return bridge_pipeline.json_schema_for(ws.check_schema(inp["schema"], "S"))
    raise ValueError(fn)


family("watch_spec_output", "check_schema(schema, where); check_output(schema, data); schema_prompt(schema); pipeline._json_from_text; pipeline.json_schema_for",
       "src/ampi_tools/watch_spec.py:check_schema, check_output, schema_prompt, _scalar; src/assistant_bridge/watch/pipeline.py:_json_from_text, json_schema_for",
       note="'where' is the literal 'S' in the error texts. check_output input.schema is the raw [steps.schema] table; the case is check_output(check_schema(schema), data). "
            "json_from_text output is {ok: value} or {value_error: class name, message} (json.JSONDecodeError texts are Python's and differ between versions: the checker compares them only on 3.12); extra data keys are dropped; "
            "text is cut to its limit in code points; bool is never an int; ints may be arbitrarily large")(output_inputs)(run_output)


# ================================================================================================================ condition

def condition_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    ctx = "default"
    # check_when
    for w in [
        {"path": "item.a", "equals": 1}, {"path": "steps.x.y", "in": [1, 2]}, {"path": "run.z", "not_in": []}, {"path": "item.a", "exists": True}, {"path": "item.a", "true": True},
        {"path": "item.a", "false": True}, {"path": "item.a.b.c.d.e.f", "exists": True}, {"path": "item.a.b.c.d.e.f.g", "exists": True}, {"path": "item", "exists": True},
        {"path": "watcher.x", "exists": True}, {"path": "steps", "exists": True}, {"path": "item.a-b_c", "exists": True}, {"path": "item." + "a" * 40, "exists": True},
        {"path": "item." + "a" * 41, "exists": True}, {"path": "item.", "exists": True}, {"path": "item..a", "exists": True}, {"path": "item.a\n", "exists": True},
        {"path": "item.a\u0663", "exists": True}, {"path": "item.\u00e9", "exists": True}, {"path": "Item.a", "exists": True}, {"path": " item.a", "exists": True},
        {"path": 5, "exists": True}, {"path": None, "exists": True}, {"path": ["item.a"], "exists": True}, {"path": "item.a"}, {"path": "item.a", "equals": 1, "in": [1]},
        {"path": "item.a", "exists": True, "true": True}, {"path": "item.a", "equals": 1, "extra": 2}, {"path": "item.a", "x": 1, "y": 2}, {"equals": 1}, {},
        {"path": "item.a", "in": "ab"}, {"path": "item.a", "in": {"a": 1}}, {"path": "item.a", "in": None}, {"path": "item.a", "not_in": 5},
        {"path": "item.a", "exists": False}, {"path": "item.a", "exists": 1}, {"path": "item.a", "exists": "true"}, {"path": "item.a", "true": 1}, {"path": "item.a", "true": False},
        {"path": "item.a", "false": 0}, {"path": "item.a", "false": None}, {"path": "item.a", "equals": None}, {"path": "item.a", "equals": [1, {"b": 2}]},
        {"path": "item.a", "equals": 1.0}, {"path": "item.a", "in": [None, "", [], {}]},
    ]:
        add({"fn": "check_when", "when": w})
    for w in [None, "x", 5, [], True, [["path", "item.a"]]]:
        add({"fn": "check_when", "when": w})
    # condition over CTX; each form against many values
    paths = ["item.id", "item.n", "item.f", "item.whole", "item.yes", "item.no", "item.none", "item.empty", "item.zero", "item.list", "item.emptylist", "item.dict", "item.emptydict",
             "item.missing", "item.nested.a.b.c", "item.items.0.name", "item.big", "item.str_num", "item.list.0", "item.list.2", "steps.a.n", "steps.zz.q", "run.test", "run.id"]
    forms: list[dict] = []
    for v in [1, 1.0, 3, 3.0, "m1", "", "3", True, False, None, 0, 2.5, [], {}, ["x"], [1, "two", None, 3.5], {"b": 1, "a": "x\u00e9"}, "x\u00e9", "e\u0301", "\u00e9", 12345678901234567890]:
        forms.append({"equals": v})
    for v in [[], [1, 2, 3], ["m1", "zz"], [True], [False], [0], [None], [""], [None, "", [], {}], [3.0], [1.0], ["3"], [[1, "two", None, 3.5]], [{"b": 1, "a": "x\u00e9"}],
              [2.5, 3], [0, False], [1, True], ["caf\u00e9 \U0001F600"]]:
        forms.append({"in": v})
        forms.append({"not_in": v})
    forms += [{"exists": True}, {"true": True}, {"false": True}]
    for p in paths:
        for f in forms:
            add({"fn": "condition", "when": {"path": p, **f}, "ctx": ctx})
    # None / empty when
    for w in [None, {}, {"path": "item.nope", "equals": 1}]:
        add({"fn": "condition", "when": w, "ctx": ctx})
    # the quirks, by hand
    for label, ctx2, when in [
        ("equals true against 1", {"item": {"a": 1}}, {"path": "item.a", "equals": True}), ("equals 1 against true", {"item": {"a": True}}, {"path": "item.a", "equals": 1}),
        ("equals 1.0 against 1", {"item": {"a": 1}}, {"path": "item.a", "equals": 1.0}), ("equals 0 against false", {"item": {"a": False}}, {"path": "item.a", "equals": 0}),
        ("in [1] against true", {"item": {"a": True}}, {"path": "item.a", "in": [1]}), ("in [true] against 1.0", {"item": {"a": 1.0}}, {"path": "item.a", "in": [True]}),
        ("exists: zero counts", {"item": {"a": 0}}, {"path": "item.a", "exists": True}), ("exists: false counts", {"item": {"a": False}}, {"path": "item.a", "exists": True}),
        ("exists: 0.0 counts", {"item": {"a": 0.0}}, {"path": "item.a", "exists": True}), ("exists: whitespace text counts", {"item": {"a": " "}}, {"path": "item.a", "exists": True}),
        ("exists: empty list does not", {"item": {"a": []}}, {"path": "item.a", "exists": True}), ("exists: list holding empty does", {"item": {"a": [[]]}}, {"path": "item.a", "exists": True}),
        ("exists: empty dict does not", {"item": {"a": {}}}, {"path": "item.a", "exists": True}), ("exists: null does not", {"item": {"a": None}}, {"path": "item.a", "exists": True}),
        ("true: 1 is not true", {"item": {"a": 1}}, {"path": "item.a", "true": True}), ("false: 0 is not false", {"item": {"a": 0}}, {"path": "item.a", "false": True}),
        ("false: missing is not false", {"item": {}}, {"path": "item.a", "false": True}), ("true: 'true' is not true", {"item": {"a": "true"}}, {"path": "item.a", "true": True}),
        ("not_in with a missing value", {"item": {}}, {"path": "item.a", "not_in": ["x"]}), ("not_in null against [null]", {"item": {}}, {"path": "item.a", "not_in": [None]}),
        ("in with unhashable value (list in list)", {"item": {"a": [1]}}, {"path": "item.a", "in": [[1]]}), ("in with dict value", {"item": {"a": {"x": 1}}}, {"path": "item.a", "in": [{"x": 1}]}),
        ("equals nested list with bool/int", {"item": {"a": [True]}}, {"path": "item.a", "equals": [1]}), ("equals dict key order does not matter", {"item": {"a": {"x": 1, "y": 2}}}, {"path": "item.a", "equals": {"y": 2, "x": 1}}),
        ("equals NaN-free large", {"item": {"a": 10 ** 20}}, {"path": "item.a", "equals": 1e20}), ("equals int vs float beyond 2^53", {"item": {"a": 9007199254740993}}, {"path": "item.a", "equals": 9007199254740992.0}),
        ("equals text with different normalisation", {"item": {"a": "\u00e9"}}, {"path": "item.a", "equals": "e\u0301"}), ("equals RTL mark text", {"item": {"a": "x\u200f"}}, {"path": "item.a", "equals": "x"}),
        ("list index in path", {"steps": {"a": {"l": [{"k": 5}]}}}, {"path": "steps.a.l.0.k", "equals": 5}), ("list index out of range", {"steps": {"a": {"l": []}}}, {"path": "steps.a.l.0", "exists": True}),
        ("a text is not indexed", {"item": {"a": "abc"}}, {"path": "item.a.0", "exists": True}), ("a dict with digit keys", {"item": {"a": {"0": "z"}}}, {"path": "item.a.0", "equals": "z"}),
        ("a list index with leading zero", {"item": {"a": ["x", "y"]}}, {"path": "item.a.01", "equals": "y"}),
    ]:
        add({"fn": "condition", "when": when, "ctx": ctx2, "note": label})
    return c


def run_condition(inp: dict) -> Any:
    if inp["fn"] == "check_when":
        return ws.check_when(inp["when"], "W")
    return ws.condition(inp["when"], ctx_of(inp["ctx"]))


family("watch_spec_condition", "check_when(when, where); condition(when, ctx)", "src/ampi_tools/watch_spec.py:check_when, condition, COND_FORMS",
       note="'where' is the literal 'W'. condition uses Python equality: true == 1, 1 == 1.0, 0 == false, dict key order is irrelevant; exists is "
            "'not in (null, empty text, empty list, empty dict)' so 0, false and whitespace text exist. ctx 'default' is header.contexts.default",
       header={"contexts": CONTEXTS})(condition_inputs)(run_condition)


# ================================================================================================= manifest and risk

def _mk(label: str, text: str, extra: dict[str, Any] | None = None) -> dict:
    return pc(label, text, extra)


def manifest_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    ad = adapter
    add(_mk("only a notify", doc()))
    add(_mk("uses and triggers of every kind", doc(top=TOP + 'uses = ["home.location", "me.email"]\n', trig=(
        'type = "time.every"\nminutes = 5', 'type = "time.at"\nat = ["08:00"]\ndays = ["mon"]', 'type = "web.change"\nurl = "https://abcd"\nignore = ["x"]',
        'type = "gmail.new"\nquery = "q"\nbatch = true', 'type = "device.notification"\napp = "a.b"'))))
    add(_mk("read adapter", doc(steps=(ad("gmail.show", 'args = { ids = ["{{item.id}}"] }'),))))
    add(_mk("write adapter with fixed route", doc(steps=(ad("telegram.send", 'args = { chat = 123, text = "{{item.text}}" }'),))))
    add(_mk("write adapter with templated route (variable)", doc(steps=(ad("telegram.send", 'args = { chat = "{{item.chat}}", text = "x" }'),))))
    add(_mk("write adapter with route missing (not in args: not listed)", doc(steps=(ad("telegram.send", 'args = { text = "x" }'),))))
    add(_mk("write adapter: subject recorded, templated subject is null", doc(steps=(ad("todoist.complete", 'args = { id = "{{item.id}}" }'), ad("todoist.update", 'args = { id = 5, content = "{{item.x}}" }', sid="b")))))
    add(_mk("gmail.send high with a fixed recipient", doc(steps=(ad("gmail.send", 'args = { to = ["me@example.com"], subject = "s", body = "b" }'),))))
    add(_mk("gmail.send with a recipient from a template", doc(steps=(ad("gmail.send", 'args = { to = "{{item.from}}" }'),))))
    add(_mk("gmail.draft medium; to is a subject", doc(steps=(ad("gmail.draft", 'args = { to = "{{item.from}}" }'),))))
    add(_mk("gmail.trash high with a subject", doc(steps=(ad("gmail.trash", 'args = { ids = ["a", "b"] }'),))))
    add(_mk("todoist.delete high", doc(steps=(ad("todoist.delete", "args = { id = 1 }"),))))
    add(_mk("todoist.add medium, project fixed", doc(steps=(ad("todoist.add", 'args = { content = "x", project = "Inbox" }'),))))
    add(_mk("todoist.add medium, project templated -> high", doc(steps=(ad("todoist.add", 'args = { content = "x", project = "{{item.p}}" }'),))))
    add(_mk("todoist.add with no project given: not variable by the manifest", doc(steps=(ad("todoist.add", 'args = { content = "x" }'),))))
    add(_mk("telegram.mark_read: route and subject", doc(steps=(ad("telegram.mark_read", 'args = { chat = 5, up_to = "{{item.id}}" }'),))))
    add(_mk("telegram.annotate: route and subject", doc(steps=(ad("telegram.annotate", 'args = { chat = 5, message = "{{item.id}}", text = "n" }'),))))
    add(_mk("calendar.change: attendees and event", doc(steps=(ad("calendar.change", 'args = { attendees = ["a@x"], event = "e1" }'),))))
    add(_mk("device ops", doc(steps=(ad("device.open", 'args = { app = "com.x.y" }'), ad("device.tap", 'args = { app = "com.x.y", x = 1, y = 2 }', "t"), ad("device.remove", 'args = { app = "com.x.y" }', "r")))))
    add(_mk("args with a route given as a list or table", doc(steps=(ad("youtube.add", 'args = { playlist = ["a", "b"], playlist_name = { x = 1 } }'),))))
    add(_mk("route value with a template deep inside a list", doc(steps=(ad("telegram.send", 'args = { chat = ["{{item.c}}"] }'),))))
    add(_mk("unknown adapter op is a read", doc(steps=(ad("foo.bar"),))))
    add(_mk("igweb.inbox social read", doc(steps=(ad("igweb.inbox"), llm(), notify_md())), PROMPT))
    add(_mk("script without actions", doc(steps=(script(),)), PY))
    add(_mk("script with declared actions: fixed, list, star, undeclared routes", doc(steps=(script(
        'actions = [{ op = "gmail.send", to = ["a@x", "b@x"] }, { op = "gmail.send", to = "*" }, { op = "gmail.send" }, { op = "todoist.add", project = "P" }, '
        '{ op = "gmail.search" }, { op = "todoist.complete", id = "9" }, { op = "telegram.send", chat = 7 }]'),)), PY))
    add(_mk("script with checkout.pay: limits kept, floats and ints", doc(steps=(script(
        'actions = [{ op = "checkout.pay", site = "https://shop.example", max_amount = 12, per_week = 2.0, per_month = 9.0, card = "card-main", item = " milk " }, '
        '{ op = "checkout.pay", site = "https://shop.example", max_amount = 0.5 }, { op = "checkout.open", site = "https://shop.example" }]'),)), PY))
    add(_mk("llm structured", doc(steps=(llm(),)), PROMPT))
    add(_mk("llm agent read-only tools: medium", doc(steps=(agent('tools = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Skill"]'),)), PROMPT))
    add(_mk("llm agent no tools: medium", doc(steps=(agent(),)), PROMPT))
    add(_mk("llm agent with Edit: high", doc(steps=(agent('tools = ["Read", "Edit"]'),)), PROMPT))
    add(_mk("llm agent with Write: high", doc(steps=(agent('tools = ["Write"]'),)), PROMPT))
    add(_mk("llm agent with Bash: high", doc(steps=(agent('tools = ["Bash(ls:*)", "Bash(cat:*)"]'),)), PROMPT))
    add(_mk("llm agent with actions", doc(steps=(agent('tools = ["Read"]\nactions = [{ op = "gmail.label", id = "x" }, { op = "gmail.send", to = ["a@x"] }]'),)), PROMPT))
    add(_mk("llm agent with an allow-all route", doc(steps=(agent('actions = [{ op = "telegram.send", chat = "*" }]'),)), PROMPT))
    add(_mk("web step", doc(steps=(web(),))))
    add(_mk("everything: pascal-like", doc(top=TOP + 'uses = ["me.email"]\n', trig=('type = "gmail.new"\nquery = "in:inbox"',), steps=(
        script('args = { patterns = ["p"] }', run="lib/m"), ad("gmail.show", 'args = { ids = ["{{item.id}}"] }'), llm(), web(), notify_md(), 'id = "t"\ntype = "notify"\ntemplate = "templates/t.txt"')),
        {**PY, **PROMPT, **TEMPLATE}))
    add(_mk("two actions of the same op: reasons are listed twice, describe dedupes", doc(steps=(
        ad("todoist.add", 'args = { project = "{{item.p}}" }', "a"), ad("todoist.add", 'args = { project = "{{item.p}}" }', "b")))))
    add(_mk("non-ASCII and long values in describe: ellipsis at 120", doc(steps=(
        ad("telegram.send", 'args = { chat = "' + "\u00e9" * 130 + '" }'), ad("youtube.add", 'args = { playlist = ["' + "x" * 100 + '", "\U0001F600"] }', "y")))))
    add(_mk("describe: line breaks and invisibles in a value are flattened", doc(steps=(
        ad("telegram.send", 'args = { chat = "a\\nb\\u202ec\\u200bd\\u00a0e\\u2028f\\u0085g\\u3000h" }'),))))
    add(_mk("describe: checkout.pay caps with a long item", doc(steps=(script(
        'actions = [{ op = "checkout.pay", site = "https://shop.example", max_amount = 7.25, per_week = 1, item = "' + "i" * 80 + '", card = "' + "c" * 31 + '" }]'),)), PY))
    add(_mk("describe: web url longer than 200 is cut", doc(steps=(web(url="https://" + "u" * 250),))))
    add(_mk("describe: time.every, time.at all days and some days", doc(trig=('type = "time.every"\nminutes = 90', 'type = "time.at"\nat = ["07:00", "19:30"]',
                                                                            'type = "time.at"\nat = ["07:00"]\ndays = ["sat", "sun"]', 'type = "manual"'))))
    add(_mk("describe: trigger kinds (1)", doc(trig=(
        'type = "gmail.new"\nquery = "q"', 'type = "todoist.new"\nfilter = "f"', 'type = "telegram.new"\nchat = "c"', 'type = "youtube.new"\nchannels = "UCx"',
        'type = "threads.reply"'))))
    add(_mk("describe: trigger kinds (2)", doc(trig=('type = "instagram.comment"\nevery_minutes = 45', 'type = "manual"'))))
    add(_mk("describe: web.change ignoring patterns, device.notification", doc(trig=(
        'type = "web.change"\nurl = "https://abcd"\nignore = ["a", "b"]', 'type = "device.notification"\napp = "a.b"'))))
    add(_mk("describe: structured step shows the first enum outcomes", doc(steps=(llm(schema='schema = { n = "int", o = ["info", "gr\\u00fc\\u00dfe", "' + "z" * 40 + '"], p = ["ignored"] }'),)), PROMPT))
    add(_mk("describe: structured step with enum[...] field outcomes", doc(steps=(llm(schema='schema = { o = "enum[a|b]" }'),)), PROMPT))
    add(_mk("describe: conditions on steps", doc(steps=(NOTIFY, 'id = "m"\ntype = "notify"\ntext = "x"\nwhen = { path = "steps.n.text", exists = true }'))))
    add(_mk("describe: uses long and strange", doc(top=TOP + 'uses = ["home.location", "a' + "b" * 30 + '.c_d.e"]\n')))
    add(_mk("describe: limits shown", doc(tail='\n[limits]\nruns_per_day = 7\nllm_calls_per_day = 0\nactions_per_day = 3\n')))
    add(_mk("describe: agent with Bash and no declared actions", doc(steps=(agent('tools = ["Bash(ls:*)"]'),)), PROMPT))
    add(_mk("describe: agent with read-only tools and an action", doc(steps=(agent('tools = ["Read"]\nactions = [{ op = "gmail.label", id = "1" }]'),)), PROMPT))
    return c


def run_manifest(inp: dict) -> dict:
    spec = ws.parse(dec_files(inp["files"]), inp.get("expected_name"))
    entries = ws.manifest(spec)
    level, reasons = ws.risk(entries)
    return {"manifest": entries, "risk": [level, reasons], "grants": ws.grant_list(entries), "describe": ws.describe(spec, entries),
            "trigger_text": [ws.trigger_text(t) for t in spec.triggers], "social": spec.social}


family("watch_spec_manifest", "manifest(spec); risk(entries); grant_list(entries); describe(spec, entries); trigger_text(t)",
       "src/ampi_tools/watch_spec.py:manifest, _targets, _declared_entries, risk, grant_list, describe, trigger_text, _c, _route_text",
       note="input is a parse input (files, expected_name); output is computed from the parsed spec. describe is the owner's approval text: "
            "_c collapses whitespace runs (Python str.split(): Unicode whitespace) after replacing HIDDEN characters with spaces, then cuts at the limit in code points and adds U+2026. "
            "Manifest route/subject values keep their JSON types; templated values become null; entry key order is part of the text")(manifest_inputs)(run_manifest)


def risk_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append

    def act(op: str, route: dict | None = None, write: bool | None = None, step: str = "s") -> dict:
        return {"kind": "action", "step": step, "op": op, "write": ws.is_write(op) if write is None else write, "route": route or {}, "subject": {}}

    for label, entries in [
        ("no entries", []), ("only a trigger", [{"kind": "trigger", "type": "manual"}]), ("read action", [act("gmail.show")]),
        ("medium write", [act("todoist.complete")]), ("high write", [act("todoist.delete")]), ("medium write, fixed route", [act("telegram.send", {"chat": 5})]),
        ("medium write, variable route", [act("telegram.send", {"chat": None})]), ("medium write, star route", [act("telegram.send", {"chat": "*"})]),
        ("medium write, list route", [act("telegram.send", {"chat": [1, 2]})]), ("route value empty text counts as fixed", [act("telegram.send", {"chat": ""})]),
        ("route value zero is fixed", [act("telegram.send", {"chat": 0})]), ("two variable routes", [act("youtube.add", {"playlist": None, "playlist_name": "*"})]),
        ("high write, variable route (no double bump text for level)", [act("gmail.send", {"to": None, "cc": "*"})]), ("high write fixed", [act("gmail.send", {"to": ["a@x"]})]),
        ("write flag false on a write op", [act("gmail.send", {"to": None}, write=False)]), ("write flag true on a read op", [act("gmail.show", write=True)]),
        ("agent read-only", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Read", "Grep"]}]),
        ("agent no tools", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": []}]),
        ("agent Edit", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Read", "Edit"]}]),
        ("agent Write and Bash", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Write", "Bash(ls:*)"]}]),
        ("agent tool 'Bash()' counts as changing (.* matches empty)", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash()"]}]),
        ("agent tool 'Bash(a\\nb)' newline: . does not match, so not changing", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(a\nb)"]}]),
        ("agent tool 'Bash(x)\\n': fullmatch rejects trailing newline", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(x)\n"]}]),
        ("agent tool 'Edit\\n'", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Edit\n"]}]),
        ("agent tool 'Bash(\\u2028)': . matches U+2028", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(\u2028)"]}]),
        ("agent tool 'Bash(\\r)': . matches CR", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(\r)"]}]),
        ("agent tool 'Bash(\\u0085)'", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(\u0085)"]}]),
        ("agent tool 'Bash(x:*)(y)'", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["Bash(x:*)(y)"]}]),
        ("agent tool 'edit' lower", [{"kind": "llm", "step": "a", "mode": "agent", "model": "sonnet", "tools": ["edit"]}]),
        ("structured llm", [{"kind": "llm", "step": "a", "mode": "structured", "model": "haiku"}]),
        ("agent with both a bump to medium then high (reasons order)", [{"kind": "llm", "step": "a", "mode": "agent", "model": "m", "tools": []}, act("todoist.delete", step="b")]),
        ("high then lower keeps high and adds reasons", [act("todoist.delete", step="a"), act("todoist.complete", step="b"),
                                                          {"kind": "llm", "step": "c", "mode": "agent", "model": "m", "tools": []}]),
        ("many writes: reason text", [act("device.tap", {"app": "x"}, step="a"), act("device.clear", {"app": "x"}, step="b"), act("wolt.add", {"venue": None}, step="c")]),
        ("script, web, notify, uses entries are ignored", [{"kind": "uses", "uses": ["a"]}, {"kind": "script", "step": "s", "run": "lib/m.py"}, {"kind": "web", "step": "w", "url": "u"},
                                                           {"kind": "notify", "step": "n"}]),
        ("route empty dict on a write op", [act("gmail.archive", {})]), ("unknown write op raises KeyError", [act("foo.bar", write=True)]),
        ("entry without write key raises KeyError", [{"kind": "action", "step": "s", "op": "x", "route": {}}]),
        ("llm entry without mode raises KeyError", [{"kind": "llm", "step": "s"}]), ("agent entry without tools raises KeyError", [{"kind": "llm", "step": "s", "mode": "agent"}]),
        ("entry without kind raises KeyError", [{}]), ("route value 'x*' is fixed", [act("telegram.send", {"chat": "x*"})]),
        ("route value false is fixed", [act("telegram.send", {"chat": False})]), ("route value [] is fixed (not None or star)", [act("telegram.send", {"chat": []})]),
    ]:
        add({"fn": "risk", "entries": entries, "note": label})
        add({"fn": "grant_list", "entries": entries + [{"kind": "action", "step": "z", "op": "checkout.pay", "write": True, "route": {"site": "https://x.yz"},
                                                         "subject": {}, "limits": {"max_amount": 1.5, "per_week": 1}}]})
    for op in sorted(ws.WRITE_OPS) + ["foo.bar", "gmail.show", "", "Gmail.send", "gmail.send ", "telegram.revoke", "igweb.like"]:
        add({"fn": "is_write", "op": op})
    # route_allowed
    for g, a in [
        ({}, {}), ({}, {"x": 1}), ({"to": "a@x"}, {"to": "a@x"}), ({"to": "a@x"}, {"to": "b@x"}), ({"to": "a@x"}, {}), ({"to": ["a@x", "b@x"]}, {"to": "b@x"}),
        ({"to": ["a@x", "b@x"]}, {"to": "c@x"}), ({"to": ["a@x"]}, {}), ({"to": []}, {"to": "a"}), ({"to": None}, {"to": "anything"}), ({"to": "*"}, {}), ({"to": "*"}, {"to": [1]}),
        ({"chat": 5}, {"chat": 5}), ({"chat": 5}, {"chat": 5.0}), ({"chat": 5}, {"chat": "5"}), ({"chat": 5}, {"chat": True}), ({"chat": 1}, {"chat": True}), ({"chat": True}, {"chat": 1}),
        ({"chat": [1]}, {"chat": True}), ({"chat": [0]}, {"chat": False}), ({"chat": ["5"]}, {"chat": 5}), ({"a": "x", "b": ["y"]}, {"a": "x", "b": "y"}),
        ({"a": "x", "b": ["y"]}, {"a": "x", "b": "z"}), ({"a": "x", "b": None}, {"a": "x"}), ({"a": "x", "b": "*"}, {"a": "y"}),
        ({"to": [["a"]]}, {"to": ["a"]}), ({"to": [{"k": 1}]}, {"to": {"k": 1}}), ({"to": {"k": 1}}, {"to": {"k": 1}}), ({"to": "\u00e9"}, {"to": "e\u0301"}),
        ({"to": "a@x"}, {"to": "A@x"}), ({"to": ""}, {"to": ""}), ({"to": ""}, {}), ({"to": 0}, {"to": False}), ({"to": 0}, {"to": None}), ({"to": [None]}, {}),
    ]:
        add({"fn": "route_allowed", "granted": g, "actual": a})
    return c


def run_risk(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "risk":
        return ws.risk(inp["entries"])
    if fn == "grant_list":
        return ws.grant_list(inp["entries"])
    if fn == "is_write":
        return ws.is_write(inp["op"])
    return ws.route_allowed(inp["granted"], inp["actual"])


family("watch_spec_risk", "risk(entries); grant_list(entries); is_write(op); route_allowed(granted, actual)",
       "src/ampi_tools/watch_spec.py:risk, grant_list, is_write, route_allowed, AGENT_CHANGING_TOOLS, WRITE_OPS",
       note="entries are hand-built manifest entries. risk returns [level, reasons] (reasons keep duplicates and order; level only rises); a route value is variable when it is null or '*'. "
            "AGENT_CHANGING_TOOLS = ^(Edit|Write|Bash\\(.*\\))$ via fullmatch: '.' does not match LF only (it does match CR, U+2028, U+0085). "
            "route_allowed uses Python == (true == 1) and 'in' for lists")(risk_inputs)(run_risk)


# ====================================================================================== agent tools and acting

def tool_probes() -> list[str]:
    t = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Skill", "Edit", "Write", "Bash(ls:*)", "Bash(a:*)", "Bash(a-b:*)", "Bash(a1:*)", "Bash(" + "a" * 31 + ":*)", "Bash(" + "a" * 32 + ":*)",
         "Bash(Ls:*)", "Bash(1a:*)", "Bash(a_b:*)", "Bash(:*)", "Bash(a:)", "Bash(a)", "Bash()", "Bash", "Bash(a:*)x", "Bash(a:*) ", " Bash(a:*)", "Bash(a:*)\n", "Bash(a b:*)", "Bash(a:*,b:*)",
         "Bash(a:b)", "Bash(*)", "Bash(ls -la:*)", "Bash(a\u0661:*)", "Bash(\u00e9:*)", "Read\n", "Read ", " Read", "read", "READ", "Read(./x)", "Read(**)", "Task", "mcp__x__y", "Edit\n", "Write ", "WebFetch(domain:x.com)",
         "", "x", "Bash(a:*)(b:*)", "Bash(a:*", "bash(a:*)", "Skill(x)", "Glob*", "Grep\u200b", "Read\u0000", "Read\u202e"]
    t += [f"Bash({n}:*)" for n in sorted(ws.AGENT_FORBIDDEN_BASH | ws.PROPOSE_FORBIDDEN_BASH)]
    t += ["Bash(shx:*)", "Bash(env2:*)", "Bash(xenv:*)", "Bash(sh-:*)", "Bash(-sh:*)", "Bash(python3.12:*)", "Bash(tg-read:*)", "Bash(browse:*)", "Bash(watchers:*)"]
    return t


def agent_tools_inputs() -> list[dict]:
    return [{"tool": t} for t in tool_probes()]


def run_agent_tool(inp: dict) -> dict:
    t = inp["tool"]
    step = {"id": "a", "type": "llm", "mode": "agent", "prompt": "prompts/p.md", "tools": [t]}
    try:
        got = ws._step(step, 0, [], {"prompts/p.md": b""})
        parse = {"ok": True, "tool": got["tools"][0]}
    except ws.SpecError as e:
        parse = {"ok": False, "error": str(e)}
    m = re.fullmatch(r"Bash\(([a-z0-9-]+):\*\)", t)
    bash_name = m.group(1) if m else None
    return {
        "syntax_ok": bool(ws.AGENT_TOOL_RE.fullmatch(t)),
        "bash_name": bash_name,
        "forbidden_at_parse": bool(bash_name and bash_name in ws.AGENT_FORBIDDEN_BASH),
        "parse": parse,
        "changing": bool(ws.AGENT_CHANGING_TOOLS.fullmatch(t)),
        # server.py Daemon (watch.propose): refused for anything proposed from now on
        "propose_forbidden": bool(t.startswith("Bash(") and t[5:].split(":")[0] in ws.PROPOSE_FORBIDDEN_BASH),
        # migrate.py: an old watcher's tools are kept only if they fit the syntax and are not forbidden
        "migrate_keeps": bool(ws.AGENT_TOOL_RE.fullmatch(t) and not (t.startswith("Bash(") and t[5:].split(":", 1)[0] in ws.AGENT_FORBIDDEN_BASH)),
        "outside_group": [g for g, tools in OUTSIDE_TOOLS.items() if t in tools],
    }


family("watch_spec_agent_tools", "which tools an agent step may use (AGENT_TOOL_RE, AGENT_FORBIDDEN_BASH, PROPOSE_FORBIDDEN_BASH, AGENT_CHANGING_TOOLS, OUTSIDE_TOOLS)",
       "src/ampi_tools/watch_spec.py:_step (llm agent), AGENT_TOOL_RE, AGENT_CHANGING_TOOLS; src/ampi_tools/server.py (propose); "
       "src/assistant_bridge/watch/migrate.py; src/ampi_tools/permissions.py:OUTSIDE_TOOLS",
       note="parse = the agent step's tools check through _step ({ok, tool (stripped)} or {error}); changing = counts as acting/high risk; "
            "propose_forbidden and migrate_keeps mirror the inline expressions in server.py and migrate.py (the checker pins those lines)")(agent_tools_inputs)(run_agent_tool)


def acting_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    for tools in [[], ["Read"], ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Skill"], ["Edit"], ["Write"], ["Bash(ls:*)"], ["Read", "Bash(ls:*)"], ["Bash()"], ["edit"], ["Edit\n"], ["Bash(a\nb)"],
                  ["Bash(\u2028)"], ["Bash(x:*)\n"], ["Bash(tg-read:*)"], ["Bash(browse:*)"], ["Bash(a:*)", "Edit"], [""]]:
        for actions in [[], [{"op": "gmail.label", "id": "x"}], [{"op": "gmail.search"}]]:
            add({"kind": "agent", "tools": tools, "actions": actions})
    add({"kind": "agent", "tools": [], "actions": None})
    add({"kind": "agent", "tools": [], "actions": [{}]})
    for op in ["gmail.send", "gmail.show", "todoist.add", "foo.bar", "telegram.revoke", "wolt.order", "igweb.like", "igweb.inbox", "checkout.pay", "device.tap", "info.reveal", "", "Gmail.send"]:
        add({"kind": "adapter", "op": op})
    for op in ["gmail.send", "gmail.show", "todoist.add", "igweb.inbox", "wolt.order", "foo.bar"]:
        add({"kind": "script_action", "op": op})
    return c


def agent_acts(tools: list[str], actions: Any) -> bool:
    """pipeline.Pipeline._agent: `if any(ws.AGENT_CHANGING_TOOLS.fullmatch(t) for t in s["tools"]) or s.get("actions"):`
    counts the step as acting (st.actions += 1 and mark_acting) before it runs."""
    return bool(any(ws.AGENT_CHANGING_TOOLS.fullmatch(t) for t in tools) or actions)


def run_acting(inp: dict) -> dict:
    k = inp["kind"]
    if k == "agent":
        return {"acts": agent_acts(inp["tools"], inp["actions"]), "changing_tools": [t for t in inp["tools"] if ws.AGENT_CHANGING_TOOLS.fullmatch(t)]}
    op = inp["op"]
    if k == "adapter":
        # pipeline.Pipeline._action: refused first if op in NOT_FOR_WATCHERS; a non-test run counts a write (st.actions += 1 before the call)
        return {"refused": op in ws.NOT_FOR_WATCHERS, "acts": ws.is_write(op), "stub_in_tests": op in ws.TEST_STUB_OPS}
    return {"refused": op in ws.NOT_FOR_WATCHERS, "acts": ws.is_write(op), "write": ws.is_write(op)}


family("watch_spec_acting", "which steps count as acting (st.actions) before they run",
       "src/assistant_bridge/watch/pipeline.py:Pipeline._agent (line ~325), Pipeline._action (line ~359); src/ampi_tools/watch_spec.py:AGENT_CHANGING_TOOLS, is_write",
       note="agent: acts = any changing tool (Edit, Write, Bash(...)) or a non-empty actions list; counted once per step, before the call. "
            "adapter/script_action: acts = is_write(op) (the count is made per call). A failed run with actions > 0 is never retried (watch_spec_retry.json)")(acting_inputs)(run_acting)


# ============================================================================================================== retry

ERROR_TEXTS = [
    "", "x", "step a: the AI call failed: usage limit reached", "step a: the AI call failed: Rate limit exceeded", "step a: the AI call failed: overloaded_error",
    "step a: the AI call failed: not reachable", "step a: the AI call failed: timed out", "step a: the AI call failed: usage policy violation",
    "step a: the AI call failed: content filter", "step a: the AI call failed: content-filter", "step a: the AI call failed: content policy", "step a: the AI call failed: content-policy",
    "step a: the AI call failed: content polic", "step a: the AI call failed: contentpolicy", "step a: the AI call failed: This violates our content policy.",
    "step a: the AI call failed: violation of the policy", "step a: the AI call failed: violates the safety policy", "step a: the AI call failed: violated Anthropic's policies",
    "step a: the AI call failed: violating claude's usage policy", "step a: the AI call failed: violates our  policy", "step a: the AI call failed: violates our policy",
    "step a: the AI call failed: violates their policy", "step a: the AI call failed: stop_reason: refusal", "step a: the AI call failed: stop_reason=refusal", "step a: the AI call failed: stop_reason refusal",
    "step a: the AI call failed: stop_reason\"refusal", "step a: the AI call failed: stop_reason:::::refusal", "step a: the AI call failed: stop_reasonrefusal",
    "step a: the AI call failed: model refused", "step a: the AI call failed: the model refused to answer", "step a: the AI call failed: Claude declined", "step a: the AI call failed: claude declined it",
    "step a: the AI call failed: models refused", "step a: the AI call failed: mymodel refused", "step a: the AI call failed: model refusal",
    "step a: the AI call failed: rate limit; model refused", "step a: the AI call failed: crashed", "step a: the AI call failed: ", "step a: the AI call failed:",
    "step a: the AI call failed: USAGE POLICY", "step a: the AI call failed: Usage Policy", "step a: the AI call failed: usage\npolicy", "step a: the AI call failed: usage  policy",
    "step a: the AI call failed:\nusage policy", "step ab_1: the AI call failed: usage policy", "step a1: the AI call failed: network error", "step A: the AI call failed: usage policy",
    "step 1: the AI call failed: usage policy", "step a:the AI call failed: usage policy", "step a : the AI call failed: usage policy", "step a: the AI call failed:usage policy",
    "step a:  the AI call failed: usage policy", "Step a: x", " step a: x", "\nstep a: x", "xstep a: x", "step a: the AI's answer didn't fit: timed out", "step a: the AI's answer was empty: rate limit",
    "step a: the AI's answer", "step a: the AI answer timed out", "step a: the AI call failed: the AI's answer timed out",
    "step a: the agent failed: rate limit", "step a: the agent failed: crashed", "step a: couldn't send the message (temporary problem)", "step a: couldn't send the message (refused)",
    "step a: HTTP 503", "step a: HTTP 404", "step a: HTTP503", "step a: HTTP  500", "step a: HTTP\n500", "step a: http 502", "step a: status 500", "step a: status 5000", "step a: status 50",
    "step a: status 500x", "step a: xstatus 500", "step a: status-500", "step a: _status 500", "step a: status 500_", "step a: status 5\u0663\u0663", "step a: status \u0665\u0660\u0660",
    "step a: HTTP\u00a0500", "step a: HTTP\u3000500", "step a: HTTP 599.", "step a: error 503", "step a: 503",
    "step a: usage limit", "step a: usage  limit", "step a: usage-limit", "step a: usagelimit", "step a: rate limit", "step a: rate-limit", "step a: ratelimit", "step a: Rate Limit",
    "step a: overloaded", "step a: Overloaded", "step a: overload", "step a: overloadedx", "step a: not reachable", "step a: unreachable", "step a: not  reachable",
    "step a: timed out", "step a: time out", "step a: timedout", "step a: timeout", "step a: time  out", "step a: timed  out", "step a: time dout", "step a: timeed out", "step a: TIMED OUT",
    "step a: Timeout while reading", "step a: temporary failure", "step a: temporarily unavailable", "step a: temporar", "step a: tempora", "step a: try again later", "step a: try  again",
    "step a: tryagain", "step a: network error", "step a: Network", "step a: NETWORK", "step a: netwoork", "step a: connection reset", "step a: Connection refused", "step a: connections", "step a: connect",
    "step a: networK", "step a: networ\u212a", "step a: \u017ftatus 500", "step a: HTTP 5\u0663\u0663", "step a: ti\u212ae", "step a: rate limi\u0074", "step a: usage limit \u0130", "step a: \u0131nvalid",
    "step a: tr\u0079 again", "step a: try again", "step a: \u212a", "step a: \u017f", "step a: ti\u0131med out", "step a: s\u0131tatus 500", "step a: NETWORK\u212a",
    "step a: line1\nline2 timed out", "step a: line1\r\nrate limit", "step a: \u2028 network", "step a: caf\u00e9 \U0001F600 timed out", "step a: e\u0301 usage limit", "step a: x" * 200,
    "step a: " + "x" * 5000 + " network", "step a: " + "x" * 5000, "network error", "timed out", "usage policy", "step", "step :", "step a", "step a:", "step a: ", "step a:\n", "step a: \n",
    "step a:b: c", "step a_: c", "step _a: c", "step a-b: c", "step \u00e9: c", "step a\u0663: c", "the whole run took too long", "timed out after 300 s", "the run took too long (timed out)",
    "saving the watcher's data failed", "stopped during the run; an action may have happened", "step a: usage limit\u0000", "step a: \u202erate limit", "step a: rate\u200b limit", "step a: rate\u00a0limit",
    "step a: rate\tlimit", "step a: rate\nlimit",
]


def retry_inputs() -> list[dict]:
    c: list[dict] = []
    add = c.append
    for t in ERROR_TEXTS:
        add({"fn": "failure", "error": t})
        add({"fn": "transient", "error": t})
        add({"fn": "refused", "error": t})
    for t in ["", "x", "step a: reading Instagram text secret", "step a_b1: boom", "step A: boom", "step a:boom", "step a : boom", "xstep a: b", "\nstep a: b", "step a:", "step 1: b", "step a: b\nc",
              "step \u00e9: b", "the run took too long"]:
        for social in (False, True):
            add({"fn": "kept_error", "error": t, "social": social})
        add({"fn": "kept_error", "error": None, "social": True})
    # the retry decision (engine._finish), one row per combination of its inputs
    errs = ["usage limit", "step a: the AI call failed: rate limit", "step a: the AI call failed: usage policy", "step a: crashed", "", None, "step a: HTTP 503", "NETWORK", "networK",
            "step a: the AI's answer was empty: timed out"]
    for status in ["failed", "ok", "parked:5", "stopped", "maybe", "Failed"]:
        for has_row in (True, False):
            for actions in (0, 1, 3):
                for error in errs:
                    for attempts in (0, 1, 2, 3, 4):
                        if status != "failed" and (actions != 0 or attempts != 0 or error not in ("usage limit", "step a: crashed")):
                            continue
                        if not has_row and (attempts != 0 or error not in ("usage limit", "step a: crashed", None)):
                            continue
                        add({"fn": "retry", "status": status, "has_row": has_row, "actions": actions, "error": error, "attempts": attempts})
    add({"fn": "retry", "status": "failed", "has_row": True, "actions": 0, "error": "usage limit", "attempts": None})
    add({"fn": "constants"})
    return c


def retry_decision(status: str, has_row: bool, actions: int, error: str | None, attempts: int | None) -> dict:
    """engine.WatchEngine._finish, the statement
        if status == "failed" and row is not None and st.actions == 0 and error and TRANSIENT.search(error):
            attempts = row.get("attempts", 0)
            if attempts < len(RETRY_DELAYS) and not (social and waiting_too_long):   # the social clause is not modelled here
                retry = True; retry_at = now + RETRY_DELAYS[attempts]
    A run that acted (actions > 0, which includes a failed agent step that may have acted) is never retried."""
    eng = bridge_engine
    if status == "failed" and has_row and actions == 0 and error and eng.TRANSIENT.search(error):
        a = 0 if attempts is None else attempts
        if a < len(eng.RETRY_DELAYS):
            return {"retry": True, "delay_seconds": eng.RETRY_DELAYS[a]}
        return {"retry": False, "reason": "attempts exhausted"}
    return {"retry": False, "reason": "not eligible"}


def run_retry(inp: dict) -> Any:
    fn = inp["fn"]
    eng = bridge_engine
    if fn == "failure":
        return eng.WatchEngine._failure(inp["error"])
    if fn == "transient":
        return bool(eng.TRANSIENT.search(inp["error"]))
    if fn == "refused":
        return bool(eng.REFUSED.search(inp["error"]))
    if fn == "kept_error":
        w = SimpleNamespace(spec=SimpleNamespace(social=inp["social"]))
        return eng.WatchEngine._kept_error(w, inp["error"])
    if fn == "retry":
        return retry_decision(inp["status"], inp["has_row"], inp["actions"], inp["error"], inp["attempts"])
    if fn == "constants":
        return {"RETRY_DELAYS": list(eng.RETRY_DELAYS), "FAILS_BEFORE_FAILING": eng.FAILS_BEFORE_FAILING, "TRANSIENT": eng.TRANSIENT.pattern,
                "TRANSIENT_flags": int(eng.TRANSIENT.flags), "REFUSED": eng.REFUSED.pattern, "REFUSED_flags": int(eng.REFUSED.flags)}
    raise ValueError(fn)


family("watch_spec_retry", "engine.WatchEngine._failure; engine.TRANSIENT; engine.REFUSED; engine.WatchEngine._kept_error; the retry decision in WatchEngine._finish",
       "src/assistant_bridge/watch/engine.py:35-40, 125-143, 492-499",
       note="failure(error) -> {step, transient}. A run is retried only if status is 'failed', the item has a row, it did no action (actions == 0: an acting run, "
            "including a failed acting agent step, is never retried), the error text has a TRANSIENT match anywhere, and attempts < 3 (delays 60, 300, 1800 s). "
            "The regexes use re.I: Python matches 'K' (Kelvin sign) with k and U+017F with s; \\b and \\d are Unicode-aware; '.' in step text uses re.S "
            "(flag value in 'constants'). Flags are the compiled flag ints (re.UNICODE 32 | re.IGNORECASE 2 = 34)")(retry_inputs)(run_retry)


# ================================================================================================== regex probes

def _module_regex_names() -> dict[str, re.Pattern]:
    return {n: v for n, v in vars(ws).items() if isinstance(v, re.Pattern)}


def _pattern_sources() -> list[tuple[str, int, str]]:
    """(file, flags, pattern) of every constant pattern passed to re.* in watch_spec.py, engine.py and the other bridge files
    that call re.match/search (the ones where `$` and anchors matter)."""
    out: list[tuple[str, int, str]] = []
    seen: set[tuple[int, str]] = set()
    for e in build_inventory()["patterns"]:
        if e["pattern"] is None or (e["flags_value"] is None and e["flags"] is not None):
            continue
        in_scope = (e["file"] == "src/ampi_tools/watch_spec.py" or e["method"] in ("match", "search", "fullmatch")
                    or any(u["method"] in ("match", "search", "fullmatch") for u in e.get("uses", [])))
        if not in_scope:
            continue
        key = (e["flags_value"] or 0, e["pattern"])
        if key in seen:
            continue
        seen.add(key)
        out.append((e["file"], key[0], e["pattern"]))
    return out


GENERIC_PROBES = ["", "a", "A", "0", "9", " ", "\n", "\r", "a\n", "a\n\n", "a\r\n", "a\r", "\na", "a\x00", "\x00", "a\x00b", "\u0663", "a\u0663", "\u0663\u0663:\u0663\u0663", "\u00e9", "e\u0301", "\u202e",
                  "\u200f", "a\u200f", "\u212a", "\u017f", "\u0130", "\u0131", "\U0001F600", "a\u2028", "a\u0085", "a\u00a0", "a\u3000", "a b", "a-b", "a_b", "a.b", "a/b", "A" * 70, "a" * 1000]

POSITIVES: dict[str, list[str]] = {
    # S5 of the stage 2 design: `$` accepts one trailing LF with match/search ("vim\n" passes PACKAGE_RE.match in Python)
    r"^[a-z0-9][a-z0-9_-]{0,31}$": ["main", "vim", "a" * 32, "a" * 33, "-a"],
    r"^[a-z0-9][a-z0-9.+-]{0,62}$": ["vim", "g++", "libc6.1", "a" * 63, "a" * 64, "vim\n", "Vim"],
    ws.NAME_RE.pattern: ["a", "tick", "a-b_c", "0a", "a" * 40, "a" * 41, "A", "-a"],
    ws.STEP_ID_RE.pattern: ["a", "step_1", "a" * 32, "a" * 33, "1a", "A", "a-b"],
    ws.PATH_RE.pattern: ["watcher.toml", "lib/a.py", "a/b/c/d", "a/b/c/d/e", "_x", ".x", "a..b", "a" * 64, "a" * 65],
    ws.TIME_RE.pattern: ["00:00", "23:59", "24:00", "09:5", "1\u0663:00", "0\u0663:5\u0663", "9:00"],
    ws.MODEL_ID_RE.pattern: ["claude-abc", "claude-ab", "claude-3.5-sonnet", "claude-" + "a" * 60, "claude-" + "a" * 61, "Claude-abc"],
    ws.FIELD_RE.pattern: ["text", "text:5", "int", "number?", "bool", "text:12345", "text:123456", "text:\u0665", "bool:3?"],
    ws.LIST_RE.pattern: ["list[text]:3", "list[int:5]:999", "list[number]:1?", "list[bool]:1", "list[text:1234]:3", "list[text:12345]:3", "list[text]:\u0663"],
    ws.ENUM_RE.pattern: ["enum[a|b]", "enum[a b|c-d]?", "enum[a]", "enum[]", "enum[a||b]", "enum[\u00e9]", "enum[" + "|".join("x" * (i + 1) for i in range(20)) + "]"],
    ws.REF_RE.pattern: ["{{item.id}}", "{{ steps.a.b }}", "{{item}}", "{{items.x}}", "{{run.a.b.c.d.e.f.g}}", "{{item.\u0663}}", "x{{item.a}}y{{run.b}}", "{{item.a}}\n"],
    ws.WHOLE_REF_RE.pattern: ["{{item.id}}", " {{item.id}} ", "\n{{item.id}}\n", "{{item.id}}x", "{{item.id}}{{item.id}}", "{{item.id}}\u2028", "\u00a0{{item.id}}"],
    ws.HIDDEN_RE.pattern: ["a", "\t", "\n", "\r", "\x0b", "\x1f", "\x7f", "\x80", "\u200a", "\u200b", "\u200f", "\u2010", "\u202a", "\u202e", "\u202f", "\u2060", "\u2069", "\u206a", "\ufeff", "\ufefe", "\x00", "\x08", "\x09"],
    ws.AGENT_TOOL_RE.pattern: ["Read", "Bash(ls:*)", "Bash(ls:*)\n", "Read\n", "Bash(a_b:*)", "Skill"],
    ws.AGENT_CHANGING_TOOLS.pattern: ["Edit", "Write", "Bash(ls:*)", "Bash()", "Bash(a\nb)", "Edit\n", "Bash(x)\n", "Bash(\u2028)"],
    r"[01]\d": ["09", "1\u0663"],
    r"(item|steps|run)(\.[A-Za-z0-9_-]{1,40}){1,6}": ["item.a", "steps.x.y", "run.z", "item", "item.a\n", "item.a.b.c.d.e.f", "item.a.b.c.d.e.f.g", "watcher.x", "item.\u0663"],
    r"https://[^\s{}]{4,490}": ["https://abcd", "https://abc", "https://a b", "https://a{b}", "https://ab\u00a0c", "https://ab\u2028c", "https://abcd\n", "https://" + "a" * 490, "https://" + "a" * 491],
    r"https://[a-z0-9.-]{3,253}(:\d{1,5})?": ["https://abc", "https://ab", "https://shop.example:8443", "https://shop.example:\u0663", "https://Shop.example", "https://shop.example\n", "https://shop.example:123456"],
    r"[a-z][a-z0-9-]{0,30}": ["a", "card-main", "A", "a" * 31, "a" * 32, "a\n"],
    r"[A-Za-z][A-Za-z0-9_]{0,60}(\.[A-Za-z0-9_]{1,60}){1,8}": ["com.wolt.android", "com", "a.b", "1a.b", "a.b.c.d.e.f.g.h.i", "a.b.c.d.e.f.g.h.i.j", "a.b\n", "a.\u0663"],
    r"telegram|challegram|nekogram|nekox|nagram|exteragram|ayugram|telegraph": ["org.telegram.x", "com.telegraph.y", "com.nekox.z", "TELEGRAM", "tele gram", "com.exteragram"],
    r"[a-z][a-z0-9-]{0,30}(\.[a-z0-9_]{1,20}){0,2}": ["home.location", "a.b.c", "a.b.c.d", "A", "a-b.c_d", "a." + "b" * 21],
    r"lib/([a-z][a-z0-9_]{0,40})(?:\.py)?": ["lib/m", "lib/m.py", "lib/M", "lib/m.py\n", "lib/a" + "b" * 40, "lib/a" + "b" * 41],
    r"scripts/([A-Za-z0-9_][A-Za-z0-9_-]{0,40})(?:\.py)?": ["scripts/s", "scripts/S_1-x.py", "scripts/-x", "scripts/s.py.py", "scripts/s\n"],
    r"Bash\(([a-z0-9-]+):\*\)": ["Bash(ls:*)", "Bash(1:*)", "Bash(a_b:*)", "Bash(ls:*)\n"],
    r"[a-z]+\.[a-z_]+": ["gmail.show", "gmail", "a.b.c", "Gmail.show", "a.b2", "a.\u0633"],
    r"step ([a-z][a-z0-9_]*):": ["step a: x", "step ab_1: x", "step a:x", "step A: x", "xstep a: x", "step a :"],
    r"step ([a-z][a-z0-9_]*): (.*)": ["step a: x", "step a: x\ny", "step a:x", "step a: ", "step a:  x"],
    r"```(?:json)?\s*(\{.*\})\s*```": ['```json\n{"a": 1}\n```', '```{"a":1}```', 'x ```json {"a": {"b": 2}} ``` y', '```json\n{"a": 1}'],
    r"(^|[\s/])(browse|info|checkout|payment)([\s:]|$)": ["browse", "x browse", "/info", "checkout:", "payment\n", "browsex", "xbrowse", "browse\n", "a/payment", "info\u00a0x"],
    r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$": ["# a", "###### a ##", "####### a", "    # a", "#\u00a0a", "# a\n", "# a\n\n", "# a\r", "#  ", "#"],
    r"^\s*([-*_])(\s*\1){2,}\s*$": ["---", "- - -", "***", "___\n", "--", "- -\u00a0-", "-\n--"],
    r"^(\s*)[-*+]\s+(.*)$": ["- a", "  * b", "+ c", "-a", "- a\n", "- \n", "-\u00a0a", "- a\u2028b"],
    r"^\s*>\s?(.*)$": ["> a", ">a", ">", "  > a\n", "> a\u2028b", ">\n"],
}


def vary(s: str) -> list[str]:
    out = [s, s + "\n", s + "\n\n", s + "\r\n", s + "\u2028", "\n" + s, s + " ", s + "\x00", s + "\u200f", s + "\u00e9", s.upper(),
           s.translate({ord(str(i)): 0x0660 + i for i in range(10)})]
    seen: set[str] = set()
    uniq = []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def regex_probe_inputs() -> list[dict]:
    c: list[dict] = []
    for file, flags, pattern in _pattern_sources():
        probes = list(GENERIC_PROBES)
        for pos in POSITIVES.get(pattern, []):
            probes += vary(pos)
        seen: set[str] = set()
        probes = [p for p in probes if not (p in seen or seen.add(p))]
        c.append({"pattern": pattern, "flags": flags, "file": file, "probes": probes})
    return c


def _span(m: re.Match | None) -> Any:
    if m is None:
        return None
    return [m.start(), m.end(), list(m.groups())]


def run_regex_probe(inp: dict) -> list:
    rx = re.compile(inp["pattern"], inp["flags"])
    return [[_span(rx.match(s)), _span(rx.search(s)), _span(rx.fullmatch(s))] for s in inp["probes"]]


family("py_regex_probes", "re.compile(pattern, flags).match / .search / .fullmatch over probe strings",
       "every constant pattern in src/ampi_tools/watch_spec.py and every re.match/search/fullmatch pattern in src/assistant_bridge/**",
       note="output[i] = [match, search, fullmatch] of probes[i], each null or [start, end, groups]; "
            "spans are in code points (Python str indices), not bytes or UTF-16; groups are text or null. Probes include `$`-before-trailing-newline "
            "cases (a '$' matches before one final LF for match/search; fullmatch still requires the whole string), Unicode digits and spaces, "
            "and the Kelvin/long-s case folds")(regex_probe_inputs)(run_regex_probe)


# ==================================================================================================== tables

def tables_inputs() -> list[dict]:
    return [{"what": "constants"}]


def _tuple_jsonable(v: Any) -> Any:
    return v


def run_tables(inp: dict) -> dict:
    return {
        "NAME_RE": ws.NAME_RE.pattern, "STEP_ID_RE": ws.STEP_ID_RE.pattern, "PATH_RE": ws.PATH_RE.pattern, "TIME_RE": ws.TIME_RE.pattern, "MODEL_ID_RE": ws.MODEL_ID_RE.pattern,
        "FIELD_RE": ws.FIELD_RE.pattern, "LIST_RE": ws.LIST_RE.pattern, "ENUM_RE": ws.ENUM_RE.pattern, "REF_RE": ws.REF_RE.pattern, "WHOLE_REF_RE": ws.WHOLE_REF_RE.pattern,
        "HIDDEN_RE": ws.HIDDEN_RE.pattern, "AGENT_TOOL_RE": ws.AGENT_TOOL_RE.pattern, "AGENT_CHANGING_TOOLS": ws.AGENT_CHANGING_TOOLS.pattern,
        "DAYS": list(ws.DAYS), "MAX_FILE": ws.MAX_FILE, "MAX_SNAPSHOT": ws.MAX_SNAPSHOT, "MAX_FILES": ws.MAX_FILES, "MAX_STEPS": ws.MAX_STEPS,
        "SNAPSHOT_DIRS": list(ws.SNAPSHOT_DIRS), "MODELS": list(ws.MODELS), "STEP_TYPES": list(ws.STEP_TYPES), "COND_FORMS": list(ws.COND_FORMS),
        "TRIGGERS": ws.TRIGGERS, "LIMIT_DEFAULTS": ws.LIMIT_DEFAULTS, "LIMIT_RANGES": ws.LIMIT_RANGES, "CHECKOUT_LIMIT_KEYS": list(ws.CHECKOUT_LIMIT_KEYS),
        "WRITE_OPS": {k: {"level": v.level, "route": list(v.route), "subject": list(v.subject)} for k, v in ws.WRITE_OPS.items()},
        "NOT_FOR_WATCHERS": sorted(ws.NOT_FOR_WATCHERS), "SOCIAL_SESSION_READS": sorted(ws.SOCIAL_SESSION_READS), "SOCIAL_PREFIXES": list(ws.SOCIAL_PREFIXES),
        "SOCIAL_SESSION_WRITES": sorted(ws.SOCIAL_SESSION_WRITES), "TEST_STUB_OPS": sorted(ws.TEST_STUB_OPS), "SENDS_OUT": sorted(ws.SENDS_OUT),
        "AGENT_FORBIDDEN_BASH": sorted(ws.AGENT_FORBIDDEN_BASH), "PROPOSE_FORBIDDEN_BASH": sorted(ws.PROPOSE_FORBIDDEN_BASH),
        "OUTSIDE_TOOLS": {k: list(v) for k, v in OUTSIDE_TOOLS.items()}, "RISK_ICON": ws.RISK_ICON,
    }


family("watch_spec_tables", "the constant tables of watch_spec.py (and permissions.OUTSIDE_TOOLS)", "src/ampi_tools/watch_spec.py module level",
       note="one case; the Rust crate's tables must equal these (WRITE_OPS in file order; sets are sorted here)")(tables_inputs)(run_tables)


# ======================================================================================================= permissions

def permissions_inputs() -> list[dict]:
    names = ["", "a", "main", "Main", "my watcher", "w-1_x", "a/b", "caf\u00e9", "\U0001F600", "a\nb", "a:b", "\u0000", "x" * 300]
    c: list[dict] = [{"fn": "constants"}]
    for p in names[:6] + ["caf\u00e9"]:
        for n in names:
            c.append({"fn": "watcher_scope", "profile": p, "name": n})
    for p in ["", "main", "caf\u00e9"]:
        for place in ["", "chat", "group", "a/b", "caf\u00e9", "x" * 100]:
            for thread in [0, 1, -1, 42, 2**31, 2**53 + 1, 2**63 - 1, -(2**63)]:
                c.append({"fn": "topic_scope", "profile": p, "place": place, "thread": thread})
    return c


def run_permissions(inp: dict) -> Any:
    fn = inp["fn"]
    if fn == "constants":
        return {"OUTSIDE_TOOLS": {k: list(v) for k, v in OUTSIDE_TOOLS.items()}, "MAX_ROLE": MAX_ROLE}
    if fn == "watcher_scope":
        return watcher_scope(inp["profile"], inp["name"])
    if fn == "topic_scope":
        return topic_scope(inp["profile"], inp["place"], inp["thread"])
    raise ValueError(fn)


family("watch_spec_permissions", "permissions.OUTSIDE_TOOLS; permissions.MAX_ROLE; permissions.watcher_scope; permissions.topic_scope",
       "src/ampi_tools/permissions.py:42, 52, 80-85",
       note="the part of permissions.py the watcher rules mirror: the outside tool groups an agent step may be given (order kept), the highest role number, "
            "and the names of the two settings scopes. thread values stay inside 64-bit integers")(permissions_inputs)(run_permissions)

# ============================================================================================================ pyjson

def pyjson_inputs() -> list[dict]:
    texts = ["0", "-0", "-0.0", "0.0", "1", "1.0", "1e0", "1E5", "1e22", "1e21", "1e16", "1e15", "123456789012345678", "9223372036854775807", "9223372036854775808", "-9223372036854775808",
             "-9223372036854775809", "18446744073709551615", "18446744073709551616", "123456789012345678901234567890", "-123456789012345678901234567890", "1e400", "-1e400", "1e-400", "5e-324",
             "2.5e-5", "0.0001", "0.00001", "1e-7", "0.1", "0.30000000000000004", "1.7976931348623157e308", "123456789.123456789", "100000000000000000000.0", "1.5e300", "NaN", "-NaN", "Infinity",
             "-Infinity", "[NaN, Infinity, -Infinity]", "01", "1.", ".5", "+1", "0x10", "1_0", "[1, 2.0, 3e2]", '{"a": 1, "a": 2}', '{"b": 1, "a": 2}', '{"a": {"b": [1, {"c": null}]}}', '{"\u00e9": "\u00e9"}',
             '"\\u00e9\\ud83d\\ude00"', '"\\ud800"', '"\\udc00\\ud800"', '"\U0001F600"', '"\\u0000"', '"\\u2028\\u2029"', '"\\u007f"', '"\\/"', '"\\b\\f\\n\\r\\t"', '"a\tb"', '"a\nb"', "\ufeff1", " 1 ", "\u00a01",
             "", "{", "[1,]", '{"a":1,}', "'a'", "true", "True", "null", "nul", "[]", "{}", '[[[[[[[[[[1]]]]]]]]]]', "1 2", '{"a" 1}', '"\\x"', '"\\u12"', '1e', '-', '--1', '- 1',
             '{"__proto__": 1}', '{"1": 1, "10": 2, "2": 3}', '[1e2, 1E2, 100.0, 100]']
    return [{"text": t} for t in texts]


def run_pyjson(inp: dict) -> dict:
    """json.loads then json.dumps in the two flavours the code uses: default (ensure_ascii=True) and ensure_ascii=False; plus
    watch_spec._as_text of the loaded value (what a template inserts)."""
    try:
        v = json.loads(inp["text"])
    except ValueError as e:
        return {"loads_error": type(e).__name__, "message": str(e)}
    return {"dumps": json.dumps(v), "dumps_no_ascii": json.dumps(v, ensure_ascii=False), "dumps_sorted": json.dumps(v, sort_keys=True),
            "type": type(v).__name__, "as_text": ws._as_text(v)}


family("watch_spec_pyjson", "json.loads / json.dumps (default, ensure_ascii=False, sort_keys) and watch_spec._as_text of the loaded value",
       "src/ampi_tools/watch_spec.py:_as_text, trigger_identity; src/assistant_bridge/watch/pipeline.py:_json_from_text",
       note="the pyjson crate's reference: exact big ints, float repr (1e22 -> 1e+22, 5e-324, -0.0), NaN/Infinity accepted by loads and written back "
            "as NaN/Infinity, last duplicate key wins, key order kept, lone surrogates written as \\udXXX escapes. loads_error message is "
            "compared only on 3.12")(pyjson_inputs)(run_pyjson)

# ====================================================================================================== inventory

RE_METHODS = {"compile": 1, "match": 2, "search": 2, "fullmatch": 2, "sub": 4, "subn": 4, "split": 3, "findall": 2, "finditer": 2, "escape": None, "purge": None}


def _flags_of(call: ast.Call, method: str, source: str) -> tuple[str | None, int | None]:
    node: ast.expr | None = None
    for kw in call.keywords:
        if kw.arg == "flags":
            node = kw.value
    idx = RE_METHODS.get(method)
    if node is None and idx is not None and len(call.args) > idx:
        node = call.args[idx]
    if node is None:
        return None, None
    text = ast.get_source_segment(source, node) or ""
    ok = all(isinstance(n, (ast.Attribute, ast.Name, ast.BinOp, ast.BitOr, ast.Load, ast.Constant, ast.Expression)) for n in ast.walk(ast.parse(text, mode="eval")))
    if ok:
        try:
            return text, int(eval(text, {"__builtins__": {}}, {"re": re}))  # noqa: S307 - names are only `re.X` flags, checked above
        except Exception:  # noqa: BLE001
            return text, None
    return text, None


def _is_re_call(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "re" \
            and node.func.attr in RE_METHODS:
        return node.func.attr
    return None


def build_inventory() -> dict:
    files = [ROOT / "src/ampi_tools/watch_spec.py"] + sorted((ROOT / "src/assistant_bridge").rglob("*.py"), key=lambda p: p.as_posix())
    entries: list[dict] = []
    from_imports: list[dict] = []
    compiled_names: dict[str, list[dict]] = {}
    trees: dict[str, ast.AST] = {}
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        trees[rel] = tree
        parents: dict[int, ast.AST] = {}
        for n in ast.walk(tree):
            for ch in ast.iter_child_nodes(n):
                parents[id(ch)] = n
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module == "re":
                from_imports.append({"file": rel, "line": n.lineno, "names": [a.name for a in n.names]})
            method = _is_re_call(n)
            if method is None:
                continue
            call = n
            assert isinstance(call, ast.Call)
            first = call.args[0] if call.args else None
            pattern = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
            flags, flags_value = _flags_of(call, method, source)
            func = None
            p: ast.AST | None = parents.get(id(call))
            while p is not None:
                if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func = p.name
                    break
                p = parents.get(id(p))
            assigned = None
            par = parents.get(id(call))
            if method == "compile" and isinstance(par, ast.Assign) and len(par.targets) == 1:
                t = par.targets[0]
                assigned = t.id if isinstance(t, ast.Name) else (t.attr if isinstance(t, ast.Attribute) else None)
            e = {"file": rel, "line": call.lineno, "col": call.col_offset, "function": func, "method": method, "pattern": pattern,
                 "pattern_expr": None if pattern is not None else (ast.get_source_segment(source, first) if first is not None else None),
                 "flags": flags, "flags_value": flags_value, "assigned_to": assigned}
            entries.append(e)
            if assigned:
                compiled_names.setdefault(assigned, []).append(e)
    entries.sort(key=lambda e: (e["file"], e["line"], e["col"]))
    # uses of compiled patterns, by name (module-level constants are referenced as NAME or ws.NAME / module.NAME)
    for rel, tree in trees.items():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in RE_METHODS and _is_re_call(n) is None:
                v = n.func.value
                name = v.id if isinstance(v, ast.Name) else (v.attr if isinstance(v, ast.Attribute) else None)
                if name in compiled_names:
                    for e in compiled_names[name]:
                        e.setdefault("uses", []).append({"file": rel, "line": n.lineno, "method": n.func.attr})
    for e in entries:
        if "uses" in e:
            e["uses"].sort(key=lambda u: (u["file"], u["line"], u["method"]))
    return {"files": [p.relative_to(ROOT).as_posix() for p in files], "from_re_imports": from_imports, "patterns": entries}


def inventory_doc() -> dict:
    inv = build_inventory()
    return {"python": PYTHON, "generator": GENERATOR,
            "function": "every re.* call in src/ampi_tools/watch_spec.py and src/assistant_bridge/**/*.py, found with ast",
            "source": "src/ampi_tools/watch_spec.py; src/assistant_bridge/**/*.py",
            "note": "method is the re function (compile, match, search, fullmatch, sub, subn, split, findall, finditer); pattern is null when the argument is not a text "
                    "constant (then pattern_expr is its source); flags is the source text of the flags argument and flags_value its integer when it is made of re.X names; "
                    "assigned_to is the name a re.compile result is stored under and uses lists calls of that name's methods (by name, any file); lines are 1-based.",
            **inv}


# ================================================================================================== unicode tables

class _Ranges:
    def __init__(self) -> None:
        self.out: list[list[int]] = []
        self.start: int | None = None

    def feed(self, c: int, on: bool) -> None:
        if on:
            if self.start is None:
                self.start = c
        elif self.start is not None:
            self.out.append([self.start, c - 1])
            self.start = None

    def done(self) -> list[list[int]]:
        if self.start is not None:
            self.out.append([self.start, 0x10FFFF])
            self.start = None
        return self.out


CATEGORIES = ["Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Mc", "Me", "Zs", "Zl", "Zp"]


def unicode_tables() -> dict:
    rw, rs, rd = re.compile(r"\w").match, re.compile(r"\s").match, re.compile(r"\d").match
    names = ["re_w", "re_s", "re_d", "str_isspace", "str_strip_default", "str_splitlines_break", "str_isalpha", "str_isdecimal", "str_isdigit",
             "str_isnumeric", "str_isalnum", "str_isprintable"] + ["category_" + k for k in CATEGORIES] + \
            ["sigma_case_ignorable", "sigma_cased"]
    acc = {n: _Ranges() for n in names}
    lower_special: list[list[Any]] = []
    lower_to_ascii: list[list[Any]] = []
    cands: list[int] = list(range(0x80, 0x400))
    category = unicodedata.category
    for c in range(0x110000):
        ch = chr(c)
        a = acc
        a["re_w"].feed(c, rw(ch) is not None)
        a["re_s"].feed(c, rs(ch) is not None)
        a["re_d"].feed(c, rd(ch) is not None)
        a["str_isspace"].feed(c, ch.isspace())
        a["str_strip_default"].feed(c, ch.strip() == "")
        a["str_splitlines_break"].feed(c, len(("a" + ch + "b").splitlines()) == 2)
        a["str_isalpha"].feed(c, ch.isalpha())
        a["str_isdecimal"].feed(c, ch.isdecimal())
        a["str_isdigit"].feed(c, ch.isdigit())
        a["str_isnumeric"].feed(c, ch.isnumeric())
        a["str_isalnum"].feed(c, ch.isalnum())
        a["str_isprintable"].feed(c, ch.isprintable())
        cat = category(ch)
        for k in CATEGORIES:
            a["category_" + k].feed(c, cat == k)
        # The final-sigma rule of str.lower() (CPython handle_capital_sigma) skips Case_Ignorable characters and then
        # asks whether the next one is Cased; Python has no public API for either property, so they are measured
        # through the rule itself: after "A" a sigma is final when the character before it is case-ignorable or cased,
        # and after "1" only when it is cased and not case-ignorable. So sigma_cased holds the cased characters
        # that are not case-ignorable (a case-ignorable character is never tested for being cased).
        after_a = ("A" + ch + "Σ").lower().endswith("ς")
        after_1 = ("1" + ch + "Σ").lower().endswith("ς")
        a["sigma_case_ignorable"].feed(c, after_a and not after_1)
        a["sigma_cased"].feed(c, after_1)
        low = ch.lower()
        if len(low) != 1:
            lower_special.append([c, low])
        if c >= 0x80:
            if low != ch and low.isascii():
                lower_to_ascii.append([c, low])
            if c >= 0x400 and any(x.isascii() and x.isalpha() for x in low + ch.upper() + ch.casefold() + ch.swapcase()):
                cands.append(c)
    ignorecase_ascii: dict[str, list[int]] = {}
    for letter in "abcdefghijklmnopqrstuvwxyz":
        rx = re.compile(letter, re.I)
        got = [c for c in cands if rx.fullmatch(chr(c))]
        if got:
            ignorecase_ascii[letter] = got
    return {"python": PYTHON, "generator": GENERATOR, "unidata_version": unicodedata.unidata_version,
            "function": "re \\w \\s \\d (str patterns), str.isspace/strip()/splitlines/isalpha/isdecimal/isdigit/isnumeric/isalnum/isprintable, unicodedata.category",
            "source": "Python 3.12.3 re and unicodedata; used by permissions.visible (Cc, Cf, Co, Cn, Zl, Zp, U+FE00-FE0F), watch_spec (HIDDEN_RE, \\s, \\d, \\w, strip, split, lower), "
                      "engine (re.I)",
            "note": "ranges are inclusive [first, last] code points over U+0000..U+10FFFF (surrogates included). Category and property tables depend on unidata_version "
                    "(Cn changes with every Unicode release), so a checker on another Python only compares them when unidata_version is equal. "
                    "lower_special lists code points whose str.lower() is not exactly one code point; lower_to_ascii the non-ASCII ones that lowercase to ASCII text "
                    "(Kelvin sign U+212A -> k, U+0130 -> i + U+0307); ignorecase_ascii lists, per ASCII letter, the non-ASCII code points a re.I pattern of that "
                    "letter matches (Kelvin sign for k, long s for s).",
            "tables": {n: acc[n].done() for n in names}, "lower_special": lower_special, "lower_to_ascii": lower_to_ascii,
            "ignorecase_ascii": ignorecase_ascii}


# ============================================================================================================ files

def family_doc(fam: Family) -> dict:
    head: dict[str, Any] = {"python": PYTHON, "generator": GENERATOR, "function": fam.function, "source": fam.source}
    if fam.note:
        head["note"] = fam.note
    head.update(fam.header)
    head["cases"] = [compute(fam.run, inp) for inp in fam.inputs]
    return head


def dumps_family(doc_: dict) -> str:
    """One case per line: small diffs, and the file stays much smaller than indent=1."""
    head = {k: v for k, v in doc_.items() if k != "cases"}
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=True)}" for k, v in head.items()]
    cases = ",\n".join("  " + json.dumps(c, ensure_ascii=True) for c in doc_["cases"])
    return "{\n" + ",\n".join(lines) + ',\n "cases": [\n' + cases + "\n ]\n}\n"


def dumps_inventory(doc_: dict) -> str:
    head = {k: v for k, v in doc_.items() if k != "patterns"}
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=True)}" for k, v in head.items()]
    pats = ",\n".join("  " + json.dumps(p, ensure_ascii=True) for p in doc_["patterns"])
    return "{\n" + ",\n".join(lines) + ',\n "patterns": [\n' + pats + "\n ]\n}\n"


def dumps_unicode(doc_: dict) -> str:
    comp = {"separators": (",", ":"), "ensure_ascii": True}
    head = {k: v for k, v in doc_.items() if k not in ("tables", "lower_special", "lower_to_ascii", "ignorecase_ascii")}
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=True)}" for k, v in head.items()]
    tables = ",\n".join(f"  {json.dumps(k)}: {json.dumps(v, **comp)}" for k, v in doc_["tables"].items())
    lines.append(' "tables": {\n' + tables + "\n }")
    for k in ("lower_special", "lower_to_ascii", "ignorecase_ascii"):
        lines.append(f" {json.dumps(k)}: {json.dumps(doc_[k], **comp)}")
    return "{\n" + ",\n".join(lines) + "\n}\n"


FILES_WRITTEN = [f.name for f in FAMILIES] + ["py_regex_inventory", "py_unicode_tables"]
