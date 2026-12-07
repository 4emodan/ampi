# Regenerates cases/toml_values.json: what Python 3.12.3's watch_spec.parse (tomllib) and the functions after it do with
# watcher.toml documents that hold TOML dates, times and datetimes (Python `date`, `time`, `datetime` objects), huge
# integers and floats beyond f64, nesting near the recursion limit. It imports ampi_tools, so run it with the
# Python 3.12.3 of the stage 0 environment (tests/vectors/README.md), from outside the worktree (never `uv run` inside it):
#   cd /tmp && ~/.venvs/ampi-stage0/bin/python <worktree>/rust/crates/watch-spec/tests/gen_python_toml_values.py
# A case is {"note", "toml", "parse": ["ok"] | ["err", class, text], "steps": [[name, "ok", text] | [name, "err", class, text]]}.
# `text` is json.dumps(value, default=lambda o: "<" + repr(o) + ">"): an object that is not JSON is its repr in angle brackets.
import json
import os
import sys

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"must run on Python 3.12.3 (this is {sys.version.split()[0]})")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests", "vectors"))

import ampi_tools.ops  # noqa: E402,F401  (import order: avoids a circular import)
from ampi_tools import watch_spec as ws  # noqa: E402

TOP = 'name = "w"\ndescription = "d"\n'
NOTIFY = 'id = "n"\ntype = "notify"\ntext = "hi"'


def doc(trig=('type = "manual"',), steps=(NOTIFY,), top=TOP, tail=""):
    out = [top]
    for t in trig:
        out.append("\n[[triggers]]\n" + t + "\n")
    for s in steps:
        out.append("\n[[steps]]\n" + s + "\n")
    out.append(tail)
    return "".join(out)


def adapter(op="gmail.show", extra="", sid="a2"):
    return f'id = "{sid}"\ntype = "adapter"\nop = "{op}"\n{extra}'


DT, D, T, DTZ = "1979-05-27T07:32:00", "1979-05-27", "07:32:00", "1979-05-27T07:32:00Z"
DOCS = {
    "adapter args is a datetime": doc(steps=(adapter(extra=f"args = {DT}"),)),
    "adapter args is a date": doc(steps=(adapter(extra=f"args = {D}"),)),
    "adapter args is a time": doc(steps=(adapter(extra=f"args = {T}"),)),
    "adapter args holds a datetime": doc(steps=(adapter(extra=f"args = {{ a = {DT} }}"),)),
    "adapter args holds a list of dates": doc(steps=(adapter(extra=f"args = {{ a = [{D}, {T}] }}"),)),
    "telegram.send chat is a datetime": doc(steps=(adapter("telegram.send", f'args = {{ chat = {DT}, text = "x" }}'),)),
    "telegram.send chat is a date": doc(steps=(adapter("telegram.send", f'args = {{ chat = {D}, text = "x" }}'),)),
    "telegram.send text is a time": doc(steps=(adapter("telegram.send", f'args = {{ chat = 1, text = {T} }}'),)),
    "trigger type is a date": doc(trig=(f"type = {D}",)),
    "trigger type is a datetime": doc(trig=(f"type = {DTZ}",)),
    "trigger type is a time": doc(trig=(f"type = {T}",)),
    "steps is a list of a date": f'{TOP}\nsteps = [{D}]\n\n[[triggers]]\ntype = "manual"\n',
    "steps is a list of a datetime and a table": f'{TOP}\nsteps = [{DT}]\n\n[[triggers]]\ntype = "manual"\n',
    "steps is a date": f'{TOP}\nsteps = {D}\n\n[[triggers]]\ntype = "manual"\n',
    "triggers is a datetime": f'{TOP}\ntriggers = {DT}\n\n[[steps]]\n{NOTIFY}\n',
    "triggers is a list of a date": f'{TOP}\ntriggers = [{D}]\n\n[[steps]]\n{NOTIFY}\n',
    "limits is a time": doc() + f"\nlimits = {T}\n",
    "limits is a date": doc().replace("[[triggers]]", f"limits = {D}\n\n[[triggers]]", 1),
    "limits value is a date": doc(tail=f"\n[limits]\nruns_per_day = {D}\n"),
    "limits value is a datetime": doc(tail=f"\n[limits]\nrun_timeout = {DT}\n"),
    "name is a date": doc(top=f'name = {D}\ndescription = "d"\n'),
    "description is a datetime": doc(top=f'name = "w"\ndescription = {DT}\n'),
    "uses is a date": doc(top=TOP + f"uses = {D}\n"),
    "uses holds a time": doc(top=TOP + f"uses = [{T}]\n"),
    "unknown top-level key is a datetime": doc(top=TOP + f"extra = {DT}\n"),
    "notify text is a date": doc(steps=(f'id = "n"\ntype = "notify"\ntext = {D}',)),
    "notify text is a datetime": doc(steps=(f'id = "n"\ntype = "notify"\ntext = {DT}',)),
    "step id is a date": doc(steps=(f'id = {D}\ntype = "notify"\ntext = "x"',)),
    "step type is a date": doc(steps=(f'id = "n"\ntype = {D}\ntext = "x"',)),
    "step type is a datetime": doc(steps=(f'id = "n"\ntype = {DT}\ntext = "x"',)),
    "step is a date table key": doc(steps=(NOTIFY + f"\nwhen = {D}",)),
    "adapter op is a date": doc(steps=(f'id = "a"\ntype = "adapter"\nop = {D}',)),
    "adapter op is a time": doc(steps=(f'id = "a"\ntype = "adapter"\nop = {T}',)),
    "web url is a datetime": doc(steps=(f'id = "w1"\ntype = "web"\nurl = {DT}',)),
    "web max_chars is a date": doc(steps=(f'id = "w1"\ntype = "web"\nurl = "https://example.com/x"\nmax_chars = {D}',)),
    "script args is a date": doc(steps=(f'id = "s"\ntype = "script"\nrun = "lib/m"\nargs = {D}',)),
    "script args holds a datetime": doc(steps=(f'id = "s"\ntype = "script"\nrun = "lib/m"\nargs = {{ a = {DT} }}',)),
    "llm input is a datetime": doc(steps=(f'id = "ai"\ntype = "llm"\nprompt = "prompts/p.md"\nschema = {{ a = "text:10" }}\ninput = {DT}',)),
    "llm schema is a date": doc(steps=(f'id = "ai"\ntype = "llm"\nprompt = "prompts/p.md"\nschema = {D}',)),
    "llm schema value is a time": doc(steps=(f'id = "ai"\ntype = "llm"\nprompt = "prompts/p.md"\nschema = {{ a = {T} }}',)),
    "time.at at holds a time": doc(trig=(f'type = "time.at"\nat = [{T}]',)),
    "time.at at is a time": doc(trig=(f'type = "time.at"\nat = {T}',)),
    "time.at days is a date": doc(trig=(f'type = "time.at"\nat = ["07:30"]\ndays = {D}',)),
    "time.at days holds a date": doc(trig=(f'type = "time.at"\nat = ["07:30"]\ndays = [{D}]',)),
    "time.at at is a datetime": doc(trig=(f'type = "time.at"\nat = {DT}',)),
    "time.every minutes is a datetime": doc(trig=(f'type = "time.every"\nminutes = {DT}',)),
    "time.every minutes is a date": doc(trig=(f'type = "time.every"\nminutes = {D}',)),
    "time.every ok with an extra datetime": doc(trig=(f'type = "time.every"\nminutes = 5\nx = {D}',)),
    "gmail.new query is a date": doc(trig=(f'type = "gmail.new"\nquery = {D}',)),
    "gmail.new ok": doc(trig=('type = "gmail.new"\nquery = "x"',)),
    "trigger extra key is a datetime": doc(trig=(f'type = "manual"\nother = {DT}',)),
    "dates in two places": doc(trig=(f"type = {D}",), steps=(adapter(extra=f"args = {DT}"),)),
    "date as key value in a dotted table": doc(steps=(adapter(extra=f"args.a = {D}\nargs.b.c = {T}"),)),
    "date then a table under it": 'a = 1979-05-27\n[a.b]\n',
    "datetime with an offset": doc(steps=(adapter(extra="args = { a = 1979-05-27T07:32:00-07:00 }"),)),
    "datetime with a fraction": doc(steps=(adapter(extra="args = { a = 1979-05-27T07:32:00.5 }"),)),
    "date that does not exist": doc(steps=(adapter(extra="args = { a = 1979-02-30 }"),)),
    "time with a fraction": doc(steps=(adapter(extra="args = { a = 07:32:00.123456789 }"),)),
    "time at midnight": doc(steps=(adapter(extra="args = { a = 00:00:00 }"),)),
    # integers
    "int below i64::MIN": doc(steps=(adapter(extra="args = { a = -9223372036854775809 }"),)),
    "int above u64": doc(steps=(adapter(extra="args = { a = 123456789012345678901234567890 }"),)),
    "limit is a huge int": doc(tail="\n[limits]\nruns_per_day = 123456789012345678901234567890\n"),
    "hex over 4300 digits": doc(steps=(adapter(extra="args = { a = 0x" + "f" * 4301 + " }"),)),
    "octal and binary over 4300 digits": doc(steps=(adapter(extra="args = { a = 0o" + "7" * 4400 + ", b = 0b" + "1" * 15000 + " }"),)),
    "decimal of 4300 digits": doc(steps=(adapter(extra="args = { a = " + "9" * 4300 + " }"),)),
    "decimal of 4301 digits": doc(steps=(adapter(extra="args = { a = " + "9" * 4301 + " }"),)),
    "decimal of 4301 digits with underscores": doc(steps=(adapter(extra="args = { a = " + "1_" * 2150 + "1_1 }"),)),
    "negative decimal of 4301 digits": doc(steps=(adapter(extra="args = { a = -" + "9" * 4301 + " }"),)),
    "hundreds of big ints": doc(steps=(adapter(extra="args = { a = [" + ", ".join(str(10 ** 20 + i) for i in range(700)) + "] }"),)),
    "hundreds of big ints as keys": doc(steps=(adapter(extra="\n".join(f"args.k{i} = {10 ** 20 + i}" for i in range(700))),)),
    # floats
    "float 1e1000": doc(steps=(adapter(extra="args = { a = 1e1000 }"),)),
    "float 1e309": doc(steps=(adapter(extra="args = { a = [1e309, -1e309, 1.7976931348623159e308] }"),)),
    "limit is 1e1000": doc(tail="\n[limits]\nruns_per_day = 1e1000\n"),
    "limit is nan": doc(tail="\n[limits]\nruns_per_day = nan\n"),
    # nesting
    "arrays nested 300 deep": doc(steps=(adapter(extra="args = { a = " + "[" * 300 + "]" * 300 + " }"),)),
    "arrays nested 480 deep": doc(steps=(adapter(extra="args = { a = " + "[" * 480 + "]" * 480 + " }"),)),
    "arrays nested 600 deep": doc(steps=(adapter(extra="args = { a = " + "[" * 600 + "]" * 600 + " }"),)),
    "inline tables nested 150 deep": doc(steps=(adapter(extra="args = " + "{a=" * 150 + "1" + "}" * 150),)),
    "inline tables nested 320 deep": doc(steps=(adapter(extra="args = " + "{a=" * 320 + "1" + "}" * 320),)),
    "inline tables nested 400 deep": doc(steps=(adapter(extra="args = " + "{a=" * 400 + "1" + "}" * 400),)),
    "dotted key 450 deep": doc(steps=(adapter(extra="args." + ".".join(["a"] * 450) + " = 1"),)),
}


def lenient(o):
    return json.dumps(o, default=lambda x: "<" + repr(x) + ">")


def outcome(name, fn):
    try:
        return [name, "ok", lenient(fn())]
    except RecursionError:
        return [name, "toodeep"]
    except Exception as e:  # noqa: BLE001
        return [name, "err", type(e).__name__, str(e)]


def case(note, toml):
    files = {"watcher.toml": toml.encode()}
    if '"lib/m"' in toml:
        files["lib/m.py"] = b"print()"
    if '"prompts/p.md"' in toml:
        files["prompts/p.md"] = b"Do it."
    c = {"note": note, "toml": toml}
    try:
        spec = ws.parse(files)
    except ws.SpecError as e:
        c["parse"] = ["err", "SpecError", str(e)]
        return c
    except Exception as e:  # noqa: BLE001
        c["parse"] = ["err", type(e).__name__, str(e)]
        return c
    c["parse"] = ["ok"]
    steps = [outcome("triggers", lambda: spec.triggers), outcome("steps", lambda: spec.steps),
             outcome("limits", lambda: spec.limits), outcome("dumps_steps", lambda: json.dumps(spec.steps)),
             outcome("dumps_triggers", lambda: json.dumps(spec.triggers))]
    holder = []

    def man():
        holder.append(ws.manifest(spec))
        return holder[0]

    steps.append(outcome("manifest", man))
    if holder:
        steps.append(outcome("risk", lambda: ws.risk(holder[0])))
        steps.append(outcome("grant_list", lambda: ws.grant_list(holder[0])))
        steps.append(outcome("describe", lambda: ws.describe(spec, holder[0])))
    for i, t in enumerate(spec.triggers):
        steps.append(outcome(f"identity:{i}", lambda t=t: ws.trigger_identity(t)))
        steps.append(outcome(f"trigger_text:{i}", lambda t=t: ws.trigger_text(t)))
    c["steps"] = steps
    return c


def main():
    out = os.path.join(HERE, "cases", "toml_values.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    cases = [case(n, t) for n, t in DOCS.items()]
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"python": "3.12.3", "generator": "gen_python_toml_values.py", "cases": cases}, f, ensure_ascii=True, indent=0)
        f.write("\n")
    kinds = {}
    for c in cases:
        k = c["parse"][0] if c["parse"][0] == "ok" else c["parse"][1]
        kinds[k] = kinds.get(k, 0) + 1
    print(len(cases), "cases", kinds, file=sys.stderr)


if __name__ == "__main__":
    main()
