# Regenerates cases/tomllib_cases.json: documents and what Python 3.12.3's tomllib.loads makes of them.
# Standalone (no project imports), so run it outside the worktree, with the reference Python (WSL):
#   cd /tmp && ~/.local/bin/uv run --no-project --python 3.12.3 python <worktree>/rust/crates/pytoml/tests/gen_python_tomllib.py <worktree>/rust/crates/pytoml/tests/cases/tomllib_cases.json
# (`--no-project`: never `uv run` inside the worktree, it would replace the worktree's .venv.)
# Regenerating with unchanged code leaves the file byte-identical (a fixed seed, no clock).
#
# Documents: the watcher.toml of every stage 2a vector (tests/vectors), a handwritten list of edge cases, seeded
# mutations of both, seeded random documents built from a few reused keys (so tables, dotted keys and arrays of
# tables collide), and nesting probes around the recursion limit.
#
# A case is {"src": text, "ok": text, "iso": [...]} or {"src": text, "err": [class, message]}.
#   ok   json.dumps(value) with ensure_ascii; a date/time/datetime is {"\u0000datetime": T} where T is the text
#        ("<class name>:<isoformat()>", as pyjson::Foreign holds it); an int of more
#        than 4000 digits is {"\u0000bigint": "<digits>:<first 30>:<last 30>:<digit sum>"}.
#   iso  "<obj.isoformat()>|<repr(obj)>" of every date/time/datetime, depth first in document order.
import datetime as dt
import glob
import inspect
import json
import os
import random
import subprocess
import sys
import tomllib

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"must run on Python 3.12.3 (this is {sys.version.split()[0]})")

HERE = os.path.dirname(os.path.abspath(__file__))
VECTORS = os.path.join(HERE, "..", "..", "..", "..", "tests", "vectors")
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "cases", "tomllib_cases.json")

# --------------------------------------------------------------------------------------------------- the encoding


def canon(v, iso):
    if isinstance(v, bool) or isinstance(v, float) or isinstance(v, str):
        return v
    if isinstance(v, int):
        sys.set_int_max_str_digits(0)
        try:
            digits = str(abs(v))
        finally:
            sys.set_int_max_str_digits(4300)
        if len(digits) > 4000:
            total = sum(int(c) for c in digits)
            return {"\0bigint": f"{len(digits)}:{digits[:30]}:{digits[-30:]}:{total}"}
        return v
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        iso.append(v.isoformat() + "|" + repr(v))
        return {"\0datetime": f"{type(v).__name__}:{v.isoformat()}"}
    if isinstance(v, list):
        return [canon(x, iso) for x in v]
    if isinstance(v, dict):
        return {k: canon(x, iso) for k, x in v.items()}
    raise TypeError(type(v))


def frames_below():
    """The frames on the stack, counting the caller of this function (and what is below it)."""
    n, f = 0, sys._getframe(1)
    while f is not None:
        n, f = n + 1, f.f_back
    return n


def loads_ok(src):
    """False if tomllib.loads(src) is a RecursionError. (Called from main(), like run(): the same stack depth.)"""
    try:
        tomllib.loads(src)
    except RecursionError:
        return False
    except Exception:
        return True  # an ordinary error is not the limit
    return True


def run(src):
    """The case for `src`, or None if the result cannot be encoded (nested past what json.dumps takes)."""
    try:
        value = tomllib.loads(src)
    except tomllib.TOMLDecodeError as e:
        return {"src": src, "err": ["TOMLDecodeError", str(e)]}
    except (RecursionError, ValueError, IndexError, KeyError, TypeError) as e:
        return {"src": src, "err": [type(e).__name__, str(e)]}
    iso = []
    try:
        text = json.dumps(canon(value, iso), ensure_ascii=True)
    except RecursionError:
        return None
    return {"src": src, "ok": text, "iso": iso}


def run_frames():
    """How many Python frames are on the stack when run() calls tomllib.loads (called from main(), like run())."""
    return frames_below()


# ----------------------------------------------------------------------------------------------- the documents

EDGE = [
    "", "\n", "\n\n", " ", "\t", "# c", "# c\n", "#\x00", "# \x7f", "#\x01\n", "\r", "\r\n", "a=1\r\nb=2\r\n", "a=1\rb=2",
    "a = 1\r\r\nb = 2", "\ufeffa=1", "a=1\x00", "\x00", "\x7f", "\x0b", "\x0c", "\u00a0a=1", "\u3000a=1", "\u2028",
    "a=1\u2028b=2", "a=1 \u00a0", "a = 1 # c\u00e9\n", "a = 1 # \u2028\n",
    # keys
    "a=1", "a = 1", "a= 1", "a =1", "a=", "a", "=1", " = 1", "a b = 1", "a.b = 1", "a . b = 1", "a. b = 1", "a .b = 1",
    "a.=1", ".a=1", "a..b=1", "a.b.c.d.e = 1", '"a"=1', "'a'=1", '"a b"=1', "'a b'=1", '""=1', "''=1", '"a".b=1',
    "a.'b'.\"c\" = 1", '"a"."a" = 1', 'a."a" = 1\na.a = 2', '"\\u0061" = 1\na = 2', "A-b_c1 = 1", "1 = 1", "1.2 = 1", "-1 = 1",
    "_ = 1", "- = 1", "\u00e9 = 1", '"\u00e9" = 1', '"\U0001F600" = 1', "a = 1\na = 2", "a = 1\nb = 2\na = 3", 'a = 1\n"a" = 2',
    "a.b = 1\na.b = 2", "a.b = 1\na = 2", "a = 1\na.b = 2", "a.b = 1\na.c = 2", "a.b.c = 1\na.b.d = 2\na.e = 3",
    "a = { b = 1 }\na.c = 2", "a = { b = 1 }\na.b = 2", "a = []\na.b = 1", "a.b = 1\n[a]\nc = 2", "[a]\nb = 1\n[a.c]\nd = 2",
    "[a.b]\nc = 1\n[a]\nd = 2", "[a]\n[a]", "[a]\nb=1\n[a]", "[a.b]\n[a.b]", "[a]\n[a.b]\n[a]", "[a.b.c]\n[a.b]\n[a]",
    "[a]\nb.c = 1\n[a.b]", "[a]\nb.c = 1\n[a.b.d]", "[a.b]\n[a]\nb.c = 1", "a.b.c = 1\n[a.b]", "a.b.c = 1\n[a]",
    "a.b.c = 1\n[a.b.d]", "a.b.c = 1\n[[a.b.d]]", "[a]\nb = 1\n[a.b]", "[a]\nb = 1\n[a.b.c]", "[a]\nb = 1\n[[a.b]]", "b = 1\n[b]", "b = 1\n[[b]]",
    "[b]\nb = 1\n[[b]]", "[[b]]\n[b]", "[[a]]\n[a.b]\n[[a]]\n[a.b]", "[[a]]\nx=1\n[[a]]\nx=2", "[[a]]\n[a.b]\n[a.b]",
    "[[a.b]]\n[[a.b]]\n[a]", "[[a]]\n[[a.b]]\n[[a]]\n[[a.b]]", "[[a]]\n[a.b]\n[[a.c]]\n[a.c.d]",
    "[a]\nb = [{c = 1}]\n[[a.b]]", "a = [{b = 1}]\n[[a]]", "a = [1]\n[[a]]", "a = []\n[[a]]", "a = {}\n[a]", "a = {}\n[a.b]",
    "a = {b = {}}\n[a.b]", "a = {b = {}}\n[a.c]", "a = {b = {}}\n[[a.c]]", "a = [{}]\n[a.b]", "a = [[1]]\n[a.b]",
    "[a]\nb = {}\n[a.b.c]", "[a]\nb = []\n[a.b.c]", "[[a]]\nb = []\n[a.b.c]", "[[a]]\nb = []\n[[a.b]]",
    "[a.b]\nc = 1\n[a.d]\n[a]", "[a]\n[b]\n[a.c]", "[ a ]", "[a ]", "[ a]", "[a.b ]", "[ a . b ]", "[ ]", "[]", "[[]]", "[[a]", "[a]]",
    "[a]]", "[[a]] ", "[[a]]  # c", "[a] x", "[a] # c", "[a]# c", "[[a]]# c", "[a\n]", "[a.]", "[.a]", "[a..b]", '["a"]', "['a']",
    '["a.b"]', "['a'.b]", "[\"\"]", "[[\"a\"]]", "[ [a]]", "[[ a ]]", "[[a] ]", "[a]\n\n\n[b]", "  [a]", "\t[a]", "[a]\t", "[=]", "[1]", "[-]",
    "[a.1]", "[a-b._c]",
    # values: strings
    'a = "x"', "a = 'x'", 'a = ""', "a = ''", 'a = "x', "a = 'x", 'a = "x\nb"', "a = 'x\nb'", 'a = "x"y', 'a = "\\"', 'a = "\\q"',
    'a = "\\', 'a = "\\u00e9"', 'a = "\\u00E9"', 'a = "\\u00e"', 'a = "\\u00"', 'a = "\\u"', 'a = "\\U0001F600"', 'a = "\\U0001f600"',
    'a = "\\U00110000"', 'a = "\\U0010FFFF"', 'a = "\\uD800"', 'a = "\\uDFFF"', 'a = "\\uDBFF"', 'a = "\\uE000"', 'a = "\\u0000"',
    'a = "\\U00000000"', 'a = "\\U0000000"', 'a = "\\Uffffffff"', 'a = "\\uGGGG"', 'a = "\\u+123"', 'a = "\\u 123"', 'a = "\\u\u0663123"',
    'a = "\\b\\t\\n\\f\\r\\"\\\\"', 'a = "\\a"', 'a = "\\e"', 'a = "\\x41"', 'a = "\\/"', 'a = "\\0"', 'a = "\\ "', 'a = "\\\n"', 'a = "\\\t"',
    'a = "tab\there"', 'a = "\x01"', 'a = "\x7f"', 'a = "\x1f"', 'a = "\x00"', 'a = "\r"', 'a = "\u0085"', 'a = "\u2028"', 'a = "\u00e9\U0001F600"',
    'a = "\\u00e9\\u0301"', "a = 'x\ty'", "a = '\x01'", "a = '\x7f'", "a = '\\'", "a = '\\u00e9'", "a = '\"'", 'a = "\'"',
    'a = """x"""', 'a = """\nx"""', 'a = """\n\nx"""', 'a = """\r\nx"""', 'a = """x\ny"""', 'a = """x\r\ny"""', 'a = """x\ry"""', 'a = """"""',
    'a = """"x"""', 'a = """x""""', 'a = """x"""""', 'a = """x""""""', 'a = """x"""x"""', 'a = """x""""x"""', 'a = """x', 'a = """x"',
    'a = """x""', 'a = """\\\nx"""', 'a = """\\\n   x"""', 'a = """x\\\n\n\n   y"""', 'a = """x\\   \n   y"""', 'a = """x\\\t\n y"""',
    'a = """x\\ y"""', 'a = """x\\  """', 'a = """x\\  ', 'a = """x\\ \n  ', 'a = """x\\', 'a = """x\\\n', 'a = """x\\\n"""', 'a = """x\\ """',
    'a = """\\\n"""', 'a = """\\\n\\\n"""', 'a = """\\q"""', 'a = """\\u0041"""', 'a = """\\U0001F600"""', 'a = """\\uD800"""',
    'a = """\x01"""', 'a = """\x7f"""', 'a = """\t"""', 'a = """\x00"""', 'a = """\u00e9"""', 'a = """""\\""""', 'a = """\\"""""',
    "a = '''x'''", "a = '''\nx'''", "a = '''\n\nx'''", "a = '''\r\nx'''", "a = '''x\ny'''", "a = '''x\r\ny'''", "a = '''x\ry'''", "a = ''''''",
    "a = ''''x'''", "a = '''x''''", "a = '''x'''''", "a = '''x''''''", "a = '''x'''x'''", "a = '''x'", "a = '''x''", "a = '''x",
    "a = '''\\n'''", "a = '''\x01'''", "a = '''\x7f'''", "a = '''\t'''", "a = '''\x00'''", "a = '''\u00e9'''", "a = '''\\\nx'''",
    "a = '''''\\'''''", "a = '''x'''\nb = '''y'''", "a = '''x''' # c", "a = '''x'''  b",
    'a = "x" # c', 'a = "x"# c', 'a = "x" b', 'a = "x"\n  b = "y"', 'a = "\\u00e9" "', 'a = "x""y"',
    # booleans
    "a = true", "a = false", "a = True", "a = TRUE", "a = tru", "a = truee", "a = true1", "a = true false", "a = t", "a = f", "a = falsey",
    "a = [true, false]", "a = [truefalse]", "a = [true false]",
    # integers
    "a = 0", "a = 1", "a = -1", "a = +1", "a = +0", "a = -0", "a = 00", "a = 01", "a = -01", "a = +01", "a = 1_000", "a = 1__000", "a = _1",
    "a = 1_", "a = 0_1", "a = 1_0_0", "a = +1_0", "a = -1_0", "a = 0x", "a = 0x1", "a = 0xdead_BEEF", "a = 0XFF", "a = 0xf_", "a = 0x_f",
    "a = 0xg", "a = -0x1", "a = +0x1", "a = 0o7", "a = 0o8", "a = 0o", "a = 0o_7", "a = 0o7_7", "a = 0O7", "a = 0b1", "a = 0b2", "a = 0b",
    "a = 0b1_0", "a = 0b_1", "a = 0B1", "a = 0b0000", "a = 0x0000", "a = 0o000", "a = 0x00ff", "a = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFF",
    "a = 0b" + "1" * 200, "a = 0o" + "7" * 100, "a = 0x" + "f" * 100, "a = 0x" + "0" * 100 + "1", "a = 0x" + "1" + "0" * 99,
    "a = 9223372036854775807", "a = 9223372036854775808", "a = -9223372036854775808", "a = -9223372036854775809",
    "a = 18446744073709551615", "a = 18446744073709551616", "a = 123456789012345678901234567890", "a = " + "9" * 4300, "a = " + "9" * 4301,
    "a = -" + "9" * 4300, "a = -" + "9" * 4301, "a = +" + "9" * 4301, "a = " + "1_" * 2149 + "1", "a = " + "1_" * 2150 + "1",
    "a = 1" + "_0" * 4300, "a = 1" + "_0" * 4301, "a = 0x" + "f" * 4000, "a = 0x" + "f" * 4301, "a = 0o" + "7" * 4400, "a = 0b" + "1" * 20000,
    "a = [" + "9" * 4301 + "]", "a = { b = " + "9" * 4301 + " }", "a = 1" + "0" * 4300 + "\nb = 1", "a = 1.5\nb = " + "9" * 4301,
    "a = 0x1.5", "a = 0b1.5", "a = 0o1.5", "a = 0b10e3", "a = 1.5.5", "a = 1e1e1", "a = 1 2", "a = 1,2", "a = 1\n2", "a = 0x1 0x2",
    "a = 0xDEADBEEF\nb = 0b101\nc = 0o755",
    # floats
    "a = 1.0", "a = 0.0", "a = -0.0", "a = +0.0", "a = 1.5", "a = -1.5", "a = +1.5", "a = 1e5", "a = 1E5", "a = 1e+5", "a = 1e-5", "a = 1e05",
    "a = 1.5e5", "a = 1.5E-5", "a = 1_0.5", "a = 1.5_5", "a = 1.5_", "a = 1._5", "a = 1_.5", "a = 1e_5", "a = 1e5_", "a = 1e1_0", "a = 1e1__0",
    "a = 1.", "a = .5", "a = -.5", "a = 1.e5", "a = 1e", "a = 1e+", "a = 1.5e", "a = 1.5e+", "a = 0.5", "a = 00.5", "a = 01.5", "a = 0e0",
    "a = 0e5", "a = -0e5", "a = 1e400", "a = -1e400", "a = 1e-400", "a = 1e99999999999999999999", "a = 1e-99999999999999999999",
    "a = 1.7976931348623157e308", "a = 1.7976931348623159e308", "a = 2.2250738585072014e-308", "a = 5e-324", "a = 2e-324", "a = 2.4703282292062327e-324",
    "a = 2.4703282292062328e-324", "a = 0.1", "a = 0.30000000000000004", "a = 123456789.123456789", "a = 1" + "0" * 400 + ".5",
    "a = 1." + "0" * 500 + "1", "a = 0." + "0" * 400 + "1", "a = 1e" + "9" * 30, "a = " + "1" * 400 + "e-399", "a = 4.35", "a = 9007199254740993.0",
    "a = 9007199254740993e0", "a = 1" + "0" * 5000 + ".0",
    "a = inf", "a = +inf", "a = -inf", "a = nan", "a = +nan", "a = -nan", "a = Inf", "a = INF", "a = NaN", "a = infinity", "a = infx", "a = in", "a = na",
    "a = nanx", "a = -in", "a = +nan1", "a = inf inf", "a = [inf, nan, -inf, +nan]", "a = i", "a = n", "a = -", "a = +", "a = +-1", "a = --1", "a = - 1",
    "a = 1 . 5", "a = 1e5.5", "a = 0x1e5", "a = 1_e5",
    # dates and times
    "a = 1979-05-27", "a = 1979-05-27T07:32:00Z", "a = 1979-05-27t07:32:00z", "a = 1979-05-27 07:32:00Z", "a = 1979-05-27T07:32:00",
    "a = 1979-05-27 07:32:00", "a = 1979-05-27T07:32:00+00:00", "a = 1979-05-27T07:32:00-00:00", "a = 1979-05-27T07:32:00-07:00",
    "a = 1979-05-27T07:32:00+05:30", "a = 1979-05-27T07:32:00+23:59", "a = 1979-05-27T07:32:00-23:59", "a = 1979-05-27T07:32:00+24:00",
    "a = 1979-05-27T07:32:00+00:60", "a = 1979-05-27T07:32:00+0", "a = 1979-05-27T07:32:00+07", "a = 1979-05-27T07:32:00+0700",
    "a = 1979-05-27T07:32:00 Z", "a = 1979-05-27T07:32:00.5", "a = 1979-05-27T07:32:00.123456", "a = 1979-05-27T07:32:00.1234567",
    "a = 1979-05-27T07:32:00.999999999999Z", "a = 1979-05-27T07:32:00.000001Z", "a = 1979-05-27T07:32:00.000000Z", "a = 1979-05-27T07:32:00.",
    "a = 1979-05-27T07:32:00.Z", "a = 1979-05-27T07:32:00.5-07:00", "a = 1979-05-27T07:32", "a = 1979-05-27T07", "a = 1979-05-27T", "a = 1979-05-27T ",
    "a = 1979-05-27 ", "a = 1979-05-27 # c", "a = 1979-05-27\n", "a = 1979-05-27 07", "a = 1979-05-27  07:32:00", "a = 1979-05-27T7:32:00",
    "a = 1979-05-27T07:3:00", "a = 1979-05-27T24:00:00", "a = 1979-05-27T23:59:59", "a = 1979-05-27T23:59:60", "a = 1979-05-27T00:00:00",
    "a = 1979-5-27", "a = 1979-05-7", "a = 79-05-27", "a = 01979-05-27", "a = 12345-01-01", "a = 0000-01-01", "a = 0001-01-01", "a = 9999-12-31",
    "a = 0000-00-00", "a = 1979-00-01", "a = 1979-01-00", "a = 1979-13-01", "a = 1979-12-32", "a = 1979-02-29", "a = 1980-02-29", "a = 1900-02-29",
    "a = 2000-02-29", "a = 2100-02-29", "a = 1979-04-31", "a = 1979-06-31", "a = 1979-09-31", "a = 1979-11-31", "a = 1979-01-31", "a = 1979-02-30",
    "a = 1979-02-31", "a = 1979-02-28", "a = 1979/05/27", "a = 1979-05-27T07:32:00Zx", "a = 1979-05-27x", "a = 1979-05-27Z", "a = 1979-05-27T07:32:00+",
    "a = 2020-13-45", "a = 2020-13-45T00:00:00", "a = 0000-01-01T00:00:00Z", "a = 1979-02-30T00:00:00Z", "a = 1979-05-27T07:32:00 +01:00",
    "a = 07:32:00", "a = 07:32:00.5", "a = 07:32:00.123456", "a = 07:32:00.1234567", "a = 07:32:00.", "a = 07:32", "a = 7:32:00", "a = 07:32:00Z",
    "a = 07:32:00+01:00", "a = 24:00:00", "a = 23:59:59", "a = 23:59:60", "a = 00:00:00", "a = 00:00:00.000000", "a = 07:32:00x", "a = 07:32:00 x",
    "a = 07:32:0", "a = 07:60:00", "a = 12:34:56.789", "a = [1979-05-27, 07:32:00, 1979-05-27T07:32:00Z]", "a = {d = 1979-05-27}",
    "a = 1979-05-27\nb = 07:32:00\nc = 1979-05-27T07:32:00.5-01:30", "a = 1979-05-27\n[a.b]", "a = 1979-05-27\na.b = 1", "a = 07:32:00\n[[a]]",
    "a = 1979-05-27T07:32:00Z\n[a.b]", "a = 1\n[a.b]", "a = \"x\"\n[a.b]", "a = true\n[[a.b]]",
    # arrays
    "a = []", "a = [ ]", "a = [\n]", "a = [1]", "a = [1,]", "a = [1,,]", "a = [,]", "a = [,1]", "a = [1 2]", "a = [1,2]", "a = [1, 2, 3]",
    "a = [\n1,\n2,\n]", "a = [ # c\n1, # d\n2 # e\n]", "a = [1, # c\n]", "a = [# c\n]", "a = [#\x00\n]", "a = [# \x7f\n]", "a = [#c", "a = [#c\n",
    "a = [1,\n\n\n2]", "a = [\t1\t,\t2\t]", "a = [1", "a = [1,", "a = [", "a = [\n", "a = [1, 2", "a = [[1, 2], [3]]", "a = [[], [[]]]", "a = [1, \"a\", true]",
    "a = [{b = 1}, {b = 2}]", "a = [[1], 1]", "a = [1\n,2]", "a = [1 # c\n, 2]", "a = [1]]", "a = [1]\n]", "a = [\n1\n]\nb = 2", "a = [\r\n1\r\n]",
    "a = [\r1]", "a = [\x00]", "a = [\x01]", "a = [,\n]", "a = [1,\n,]", "a = [ \"a\" , 'b' ]", "a = [\"a\" \"b\"]", "a = [1,2,]  # c",
    "a = [[[[[]]]]]", "a = [ [ ] , [ ] ]", "a = [{}]", "a = [{},]", "a = [{ }, { }]", "a = [\n  # only a comment\n]",
    # inline tables
    "a = {}", "a = { }", "a = {b=1}", "a = { b = 1 }", "a = { b = 1, c = 2 }", "a = { b = 1, }", "a = {,}", "a = { , b = 1}", "a = {b=1,,c=2}",
    "a = {b=1\n}", "a = {\nb=1}", "a = {b=1,\nc=2}", "a = {b=\n1}", "a = {b=1 # c\n}", "a = {b=1", "a = {b=1,", "a = {b", "a = {b=", "a = {", "a = {\n}",
    "a = {b=1} x", "a = {b=1}\nb = 2", "a = {b=1}}", "a = {b=1, b=2}", "a = {b=1, 'b'=2}", "a = {b.c=1, b.d=2}", "a = {b.c=1, b=2}", "a = {b=1, b.c=2}",
    "a = {b={c=1}, b.d=2}", "a = {b={c=1}, b={d=2}}", "a = {b={c=1}, b.c=2}", "a = {b.c.d=1, b.c.e=2}", "a = {b.c.d=1, b.e=2, b.c.f=3}", "a = {b=[1], b.c=2}",
    "a = {b=[], b.c=2}", "a = {b=[{}], b.c=2}", "a = {b=[{}], c=1, b.c=2}", "a = {b={}, c=1, b.c=2}", "a = {b={}, b.c=2}", "a = {b=1, c.d=2}", "a = {b={c={}}, b.c.d=1}",
    "a = {b={c={}}, e=1, b.c.d=1}", "a = {b={c=1}, e=1, b.d=1}", "a = {b.c={d=1}, b.c.e=2}", "a = {b.c={d=1}, e=1, b.c.e=2}", "a = {b.c=[1], e=1, b.c.e=2}",
    "a = {b.c={d=1}, b.e=1}", "a = {b={}, c={}, d=1, b.x=1}", "a = {b={c=1,},}", "a = {b={c=1,}}", "a = {\"b\"=1, 'c'=2}", "a = {b = {c = {d = {e = 1}}}}",
    "a = {b = [{c = {d = [1]}}]}", "a = {b=1}\na.c=2", "a = {b=1}\n[a]", "a = {b=1}\n[a.c]", "a = {b={c=1}}\n[a.b]", "a = {b={c=1}}\n[[a.b]]", "a = {b=[1]}\n[[a.b]]",
    "a = {b=[1]}\n[a.b.c]", "[t]\na = {b=1}\n[t.a.c]", "[t]\na = {b=1}\n[t.a]", "[t]\na = {b=1}\n[[t.a.x]]", "[[t]]\na = {b=1}\n[[t]]\na = {b=2}",
    "[[t]]\na = [1]\n[[t]]\na = [2]", "a.b = {c=1}\n[a.b]", "a.b = {c=1}\n[a.b.c]", "a.b = {c=1}\na.b.d = 2", "a.b = {c=1}\na.d = 2", "a.b = [1]\na.b.c = 2", "a.b = []\na.b = []",
    "a = {b=1}\na = {c=2}", "a = {b=1}\nb = {c=2}\n[b.d]", "{}", "{a=1}", "a = {b=1}c", "a = { b = 1 }# c", "a = {b=1}   # c\n", "a={b=1}\n\n\n",
    "a = {b.c.d = 1}\n[a.b]", "a = {b.c.d = 1}\n[a.b.c]", "a = {b.c.d = 1}\n[a.b.c.d]", "a = {b.c.d = 1}\n[a.b.c.e]", "a = {b = 1}\n[a.b]",
    # misc statements
    "a = 1 b = 2", "a = 1; b = 2", "a = 1 # c\nb = 2 # d", "a = 1\n\n\nb = 2\n\n", "   a = 1", "\ta = 1", "a = 1   ", "a\t=\t1", "a=1\n=2", "a=1\n[", "a=1\n[[", "a=1\n]",
    "a=1\n}", "a=1\n{", "a=1\n,", "a=1\n'", "a=1\n\"", "a=1\n#", "a=1\n!", "!a=1", "@", "a=1\n\\", "a = \\", "a = $", "a = @", "a = ?", "a = ~", "a = `x`", "a = (1)",
    "a = <1>", "a = 1 +", "a = 1 + 2", "a = 'x' 'y'", "a = \"x\" \"y\"", "a = 1,", "a = ,", "a =\n1", "a\n= 1", "a.\nb = 1", "a = \"x\n", "a = x", "a = abc", "a = bare",
    "[a]\nb = 1\n\n[c]\nd = 2", "# comment only\n", "# c\n# d\n", "a = 1\n# c", "a = 1 # c", "a = 1 #", "a = 1#", "a = 1\n  # c\n  b = 2", "\n\n  \n a = 1",
    "a = 1\n[b]\nc = 2\n[[d]]\ne = 3\n[[d]]\ne = 4\n[d.f]\ng = 5",
    'name = "w"\ndescription = "d"\n\n[[triggers]]\ntype = "manual"\n\n[[steps]]\nid = "n"\ntype = "notify"\ntext = "hi"\n',
    "[x]\n" * 3, "[[x]]\n" * 3, "[x.y]\n[x.z]\n[x.y.w]\n[x]", "[x]\ny.z = 1\n[x.y.w]", "[x]\ny.z = 1\n[x.y]", "[x.y.z]\n[x]\ny = 1", "[x.y.z]\n[x]\ny.q = 1",
    "[x]\ny.z = 1\n[w]\n[x.y.q]", "[x]\ny.z.q = 1\n[x.y]", "[x]\ny.z.q = 1\n[x.y.z]", "[x]\ny.z.q = 1\n[x.y.z.r]", "[x]\ny.z.q = 1\ny.z.r = 2\n[x.y.z.s]",
    "[x]\ny.z = 1\n[[x.y.w]]", "[x]\ny.z = 1\n[[x.y]]", "x.y.z = 1\n[x.y.w]\n", "x.y.z = 1\n[x.w]\n[x.y.q]", "x.y.z = 1\n[w]\n[x.y.q]",
]

BIG_ESCAPES = []
for cp in (0, 1, 8, 9, 10, 12, 13, 31, 32, 34, 39, 92, 127, 128, 0xA0, 0xE9, 0xFF, 0x100, 0x7FF, 0x800, 0xFFFF, 0x10000, 0x1F600, 0x10FFFF, 0xD7FF, 0xD800, 0xDBFF, 0xDC00, 0xDFFF, 0xE000, 0xFFFE, 0xFFFF, 0x110000, 0x7FFFFFFF, 0xFFFFFFFF):
    if cp <= 0xFFFF:
        BIG_ESCAPES += [f'a = "\\u{cp:04x}"', f'a = "\\u{cp:04X}"', f'a = """\\u{cp:04x}"""']
    BIG_ESCAPES += [f'a = "\\U{cp:08x}"', f'a = """\\U{cp:08X}"""', f'"\\U{cp:08x}" = 1']
for esc in "btnfr\"\\/0abdeguUvxz'  \t\n":
    BIG_ESCAPES += [f'a = "\\{esc}"', f'a = """\\{esc}"""', f'a = "x\\{esc}y"', f'"k\\{esc}" = 1', f"a = '\\{esc}'"]
for esc in "btnfr\"\\":
    BIG_ESCAPES += [f'a = "{"x" * 3}\\{esc}{"y" * 2}"']
BIG_ESCAPES += [
    'a = "\\n\\n\\n"', 'a = "\\\\n"', 'a = "\\\\\\n"', 'a = "\\\\\\"', 'a = "\\"\\"\\""', 'a = """\\"""\\""""', 'a = """a\\\n   \n   b"""',
    'a = """a\\\n\n\n\t \tb"""', 'a = """a \\\n b"""', 'a = """a\\\r\n b"""', 'a = """a\\   \r\n   b"""', 'a = """a\\\n"""', 'a = """a\\\n   """',
    'a = """a\\ \n"""', 'a = """\\ \\ \n"""', 'a = """\\\\\n"""', 'a = """\\\\ \n"""', 'a = """x\\\n\\\n\\\n y"""',
]

NUM_ODD = []
for s in ["0", "-0", "+0", "1", "12", "1_2", "1__2", "01", "0_1", "1e1", "1E1", "1e+1", "1e-1", "1.0", "1.0e1", "1_0.0_1e1_0", "0.0", "-0.0", "0e0", "0x0", "0xF", "0xf_f", "0b0", "0o0",
          "1.", ".1", "1e", "0x", "-0x1", "00", "0.", "0.e1", "1_", "_1", "+", "-", "+-1", "1.1.1", "1e1.1", "0b12", "0o78", "0xfg", "inf", "-inf", "+inf", "nan", "-nan", "+nan",
          "infinity", "1__", "0x__", "0x_", "0b_", "1e_1", "1e1_", "1_e1", "1._1", "1_.1", "0.1_", "0.1_1", "-1_0", "+1_0.5_5e+1_0", "9" * 18, "9" * 19, "9" * 20, "9" * 25, "-" + "9" * 19, "-" + "9" * 20,
          "0xffffffffffffffff", "0x10000000000000000", "0x7fffffffffffffff", "0x8000000000000000", "0b" + "1" * 63, "0b" + "1" * 64, "0b1" + "0" * 64, "0o777777777777777777777", "0o1000000000000000000000",
          "1" + "0" * 30, "1" + "0" * 30 + ".0", "1e30", "1e308", "1e309", "-1e309", "1e-308", "1e-323", "1e-324", "1e-325", "4.9e-324", "2.5e-324", "1.5e-323", "8.98846567431158e307", "1.7976931348623158e308",
          "0.000001", "0.0000001", "123456789012345678", "0.1e1", "1" * 17 + "." + "1" * 17, "5e-1", "5E-1", "9.999999999999999e22", "1e23", "1e22", "1e21", "1e16", "1e15", "123456789012345.6"]:
    NUM_ODD += [f"a = {s}", f"a = [{s}]", f"a = {{b = {s}}}", f"{s} = 1", f'a = {s} # c', f"a = {s}x", f"a = {s} {s}"]

DATE_ODD = []
for s in ["1970-01-01", "1970-01-01T00:00:00", "1970-01-01T00:00:00Z", "1970-01-01 00:00:00", "1970-01-01t00:00:00z", "1970-01-01T00:00:00.1", "1970-01-01T00:00:00.12", "1970-01-01T00:00:00.123",
          "1970-01-01T00:00:00.1234", "1970-01-01T00:00:00.12345", "1970-01-01T00:00:00.123456", "1970-01-01T00:00:00.1234567", "1970-01-01T00:00:00.1234565", "1970-01-01T00:00:00.9999999",
          "1970-01-01T00:00:00.0000001", "1970-01-01T00:00:00.000000", "1970-01-01T00:00:00.100000", "1970-01-01T00:00:00+01:00", "1970-01-01T00:00:00-01:00", "1970-01-01T00:00:00+00:00",
          "1970-01-01T00:00:00-00:00", "1970-01-01T00:00:00+23:59", "1970-01-01T00:00:00-23:59", "1970-01-01T00:00:00+01:30", "1970-01-01T00:00:00-07:00", "1970-01-01T00:00:00.5+01:00",
          "1970-01-01T23:59:59.999999Z", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59.999999Z", "9999-12-31T23:59:59+23:59", "0001-01-01T00:00:00+01:00", "0001-01-01T00:00:00-01:00",
          "2000-02-29T12:00:00", "1999-02-29", "2024-02-29", "2023-02-29", "2024-12-31", "2024-04-30", "2024-04-31", "00:00:00", "23:59:59", "23:59:59.999999", "12:00:00.5", "12:00:00.50",
          "12:00:00.123456789", "00:00", "0:00:00", "24:00:00", "1970-01-01T24:00:00", "1970-01-01T00:60:00", "1970-01-01T00:00:60", "1970-01-01T00:00:00+24:00", "1970-01-01T00:00:00+00:60",
          "1970-01-01T00:00:00 ", "1970-01-01 00:00", "1970-01-01T", "1970-01-0", "1970-1-01", "197-01-01", "1970-01-01x", "1970-01-01Tx", "1970-13-01", "1970-00-01", "1970-01-32", "1970-01-00",
          "1970-01-01T00:00:00Zz", "1970-01-01T00:00:00ZZ", "1970-01-01T00:00:00.Z", "1970-01-01T00:00:00.", "1970-01-01T00:00:00,5", "1970-01-01T00:00:00_5", "1970-01-01_00:00:00", "1970-01-01  00:00:00",
          "1970-01-01\t00:00:00", "1970-01-01 \t00:00:00", "1970-01-01T00:00:00+1:00", "1970-01-01T00:00:00+01:0", "1970-01-01T00:00:00+01-00", "1970-01-01T00:00:00 +01:00", "1970-01-01T00:00:00+01:00x",
          "1970-01-01T00:00:00+01:00:00", "1970-01-01T00:00:00.5.5", "1970-01-01T00:00:00e5", "1970-01-01-01", "1970-01-01T00:00:00-", "1970-01-01T00:00:00+", "0000-00-00T00:00:00", "0000-01-01"]:
    DATE_ODD += [f"a = {s}", f"a = [{s}]", f"a = {{b = {s}}}", f"{s} = 1", f"a = {s} # c"]

KEYS_UNICODE = []
for k in ["\u00e9", "\u00df", "\u0130", "\u212a", "\u0663", "\u0661\u0662", "\u00b2", "\u4e2d\u6587", "\U0001F600", "e\u0301", "\u202e", "\u200b", "\ufeff", "\u00a0", "\u2028", "\u0085", "\x00", "\x1f", "\x7f", "a\u0000b"]:
    KEYS_UNICODE += [f"{k} = 1", f'"{k}" = 1', f"'{k}' = 1", f'a."{k}" = 1', f"[{k}]", f'["{k}"]', f"['{k}']", f'a = "{k}"', f"a = '{k}'", f'a = """{k}"""', f"a = '''{k}'''", f"# {k}", f"a = 1 # {k}",
                     f'a = [ "{k}" ]', f'a = {{ "{k}" = 1 }}', f'a = 1\n"{k}" = 1\n"{k}" = 2', f'"{k}"."{k}" = 1', f"{k}", f"a = {k}", f"a = 1{k}", f"a = [1{k}]", f'"a{k}b" = "c{k}d"']

# some of the keys are unterminated or cut, for the position in the message
POSITIONS = []
for prefix in ["", "\n", "\n\n", "x = 1\n", "x = '\u00e9'\n", "x = '\U0001F600'\ny = 2\n", "  ", "\t", "# \u00e9\n", "[a]\n", "x = \"\u00e9\U0001F600\" "]:
    for tail in ["bad", "= 1", "a b", "a = ", "a = @", "a = 1 x", "[", "[a", "[[a]", "a = [", "a = {", "a = '", 'a = "', "a = '''", 'a = """', "a = 0x", "a = 1__1", "a = 2020-02-30", "\x00", "a = \"\\q\"", "a\x01 = 1"]:
        POSITIONS.append(prefix + tail)
        POSITIONS.append(prefix + tail + "\n")

# ------------------------------------------------------------------------------------------------- the vectors


def vector_documents():
    import base64

    docs = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "watcher.toml":
                    if isinstance(v, str):
                        docs.append(v)
                    elif isinstance(v, dict) and "b64" in v:
                        try:
                            docs.append(base64.b64decode(v["b64"]).decode())
                        except (UnicodeDecodeError, ValueError):
                            pass
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for path in sorted(glob.glob(os.path.join(VECTORS, "*.json"))):
        with open(path, encoding="utf-8") as f:
            try:
                walk(json.load(f))
            except json.JSONDecodeError:
                pass
    # the starter spec documents of the other files (spec_starter has base64 files)
    return [d for d in docs if len(d) < 20000]


# ----------------------------------------------------------------------------------------------- mutations

POOL = list("\"'[]{}=.,#\\\n\r\t \x00\x01\x7f_-+:eEtfTZz0123456789xob") + ["\u00e9", "\U0001F600", "\u2028", "\ufeff", "\u00a0", '"""', "'''", "\\u00e9", "\\U0001F600", "\\\n", "0x", "1_0", "1979-05-27", "07:32:00",
                                                                                "[[", "]]", "inf", "nan", " = ", " . ", "true", "false", "\r\n"]


def mutate(rng, s):
    kind = rng.randrange(12)
    if not s:
        return rng.choice(POOL)
    i = rng.randrange(len(s) + 1)
    if kind == 0:  # replace one char
        j = min(i, len(s) - 1)
        return s[:j] + rng.choice(POOL) + s[j + 1:]
    if kind == 1:  # insert
        return s[:i] + rng.choice(POOL) + s[i:]
    if kind == 2:  # delete
        j = min(i, len(s) - 1)
        return s[:j] + s[j + 1:]
    if kind == 3:  # truncate
        return s[:i]
    if kind == 4:  # duplicate a line
        lines = s.split("\n")
        k = rng.randrange(len(lines))
        lines.insert(k, lines[k])
        return "\n".join(lines)
    if kind == 5:  # swap two lines
        lines = s.split("\n")
        if len(lines) > 1:
            a, b = rng.randrange(len(lines)), rng.randrange(len(lines))
            lines[a], lines[b] = lines[b], lines[a]
        return "\n".join(lines)
    if kind == 6:  # duplicate a key line with another value
        lines = s.split("\n")
        k = rng.randrange(len(lines))
        if "=" in lines[k]:
            lines.insert(k + 1, lines[k].split("=")[0] + "= " + rng.choice(["1", '"x"', "{}", "[]", "[1]", "{a=1}", "1.5", "true"]))
        return "\n".join(lines)
    if kind == 7:  # replace a digit run
        digits = [m for m in range(len(s)) if s[m].isdigit()]
        if digits:
            j = rng.choice(digits)
            e = j
            while e < len(s) and s[e].isdigit():
                e += 1
            return s[:j] + rng.choice(["0", "00", "1_0", "1__0", "9" * 20, "0x1F", "0b1", "0o7", "1e5", "1.5", "-1", "+1", "1979-05-27", "07:32:00", "2020-02-30", "0" * 5, "1" + "0" * 30]) + s[e:]
        return s + rng.choice(POOL)
    if kind == 8:  # replace a quoted string by another quoting
        for q in ('"', "'"):
            a = s.find(q)
            if a >= 0:
                b = s.find(q, a + 1)
                if b > a:
                    inner = s[a + 1:b]
                    return s[:a] + rng.choice(['"""' + inner + '"""', "'''" + inner + "'''", "'" + inner + "'", '"' + inner + '"', "'" + inner, inner + '"']) + s[b + 1:]
        return s + rng.choice(POOL)
    if kind == 9:  # remove a table header's bracket
        return s.replace("[", "", 1) if "[" in s and rng.random() < 0.5 else s.replace("]", "", 1)
    if kind == 10:  # append a line
        return s + rng.choice(["\n[a]", "\n[[a]]", "\na = 1", "\na.b = 1", "\n[triggers]", "\n[[steps]]", "\n[steps.x]", "\n[limits]\nruns_per_day = 1", "\nname = 'x'", "\n[[triggers]]\ntype = 'manual'"])
    return s[:i] + s[i:i + rng.randrange(1, 6)] * rng.randrange(2, 4) + s[i + rng.randrange(1, 6):]  # repeat a stretch


# ------------------------------------------------------------------------------------------------ random documents

KEY_POOL = ["a", "b", "c", "d", '"a"', "'b'", '"e f"', '""', "a-b", "1"]


def rkey(rng):
    n = rng.choice([1, 1, 1, 2, 2, 3, 4])
    parts = [rng.choice(KEY_POOL) for _ in range(n)]
    sep = rng.choice([".", ".", " . ", ". ", " ."])
    return sep.join(parts)


def rvalue(rng, depth=0):
    r = rng.random()
    if r < 0.30 or depth > 3:
        return rng.choice(["1", "-2", "0x1f", "1.5", '"s"', "'t'", "true", "false", "1979-05-27", "07:32:00", "1979-05-27T07:32:00Z", "inf", "[]", "{}", '"""m"""', "1_000", "1e3"])
    if r < 0.62:
        n = rng.choice([0, 1, 2, 3])
        items = [rvalue(rng, depth + 1) for _ in range(n)]
        sep = rng.choice([", ", ",", " , ", ",\n  "])
        trail = rng.choice(["", "", ","])
        pre = rng.choice(["", " ", "\n"])
        return "[" + pre + sep.join(items) + (trail if items else "") + pre + "]"
    n = rng.choice([0, 1, 2, 3])
    items = [rkey(rng) + rng.choice([" = ", "=", " =", "= "]) + rvalue(rng, depth + 1) for _ in range(n)]
    trail = rng.choice(["", "", ","])
    return "{" + rng.choice(["", " "]) + ", ".join(items) + (trail if items and rng.random() < 0.15 else "") + rng.choice(["", " "]) + "}"


def random_document(rng):
    lines = []
    for _ in range(rng.randrange(1, 9)):
        r = rng.random()
        if r < 0.5:
            lines.append(rkey(rng) + rng.choice([" = ", " = ", "=", "\t=\t"]) + rvalue(rng) + rng.choice(["", "", "", " # c"]))
        elif r < 0.72:
            lines.append("[" + rng.choice(["", " "]) + rkey(rng) + rng.choice(["", " "]) + "]" + rng.choice(["", " # c"]))
        elif r < 0.92:
            lines.append("[[" + rng.choice(["", " "]) + rkey(rng) + rng.choice(["", " "]) + "]]")
        elif r < 0.96:
            lines.append("")
        else:
            lines.append("# comment")
    return "\n".join(lines) + rng.choice(["", "\n", "\n\n"])


# ------------------------------------------------------------------------------------------ the recursion limit

INNER = ["", "1", '"s"', "'s'", '"a\\u0041"', '"""a\\\n  b"""', "'''x'''", "true", "1979-05-27", "1979-05-27T01:02:03Z", "07:32:00", "0xFF", "{}", "[1]", '"\\q"', "x", "1979-02-30", "# c\n"]


def build(kind, n, inner):
    if kind == "array":
        return "x = " + "[" * n + inner + "]" * n
    if kind == "array_nl":
        return "x = " + "[#c\n" * n + inner + "\n]" * n
    if kind == "array_comma":
        return "x = " + "[ " * n + inner + " , ]" * n
    if kind == "inline":
        return "x = " + "{a=" * n + (inner or "1") + "}" * n
    if kind == "inline_dotted":
        return "x = " + "{a.b=" * n + (inner or "1") + "}" * n
    if kind == "mixed":
        return "x = " + "[{a=" * n + (inner or "1") + "}]" * n
    if kind == "array_unclosed":
        return "x = " + "[" * n + inner
    if kind == "inline_unclosed":
        return "x = " + "{a=" * n + (inner or "1")
    if kind == "array_then_key":
        return "x = " + "[" * n + inner + "]" * n + "\ny = 1"
    if kind == "table_array":
        return "[[t]]\nx = " + "[" * n + inner + "]" * n
    if kind == "table_dotted":
        return "[t.u]\nv.w = " + "[" * n + inner + "]" * n
    raise ValueError(kind)


KINDS = ["array", "array_nl", "array_comma", "inline", "inline_dotted", "mixed", "array_unclosed", "inline_unclosed", "array_then_key", "table_array", "table_dotted"]


def depth_ok(kind, inner):
    """The largest n for which the document of this kind is not a RecursionError (by trying, from main())."""
    lo, hi = 1, 1200
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if loads_ok(build(kind, mid, inner)):
            lo = mid
        else:
            hi = mid - 1
    return lo


def recursion_documents():
    docs = []
    for kind in KINDS:
        for inner in INNER:
            # loads_ok runs two frames deeper here than under run(), so the limit of run() is a little above n
            n = depth_ok(kind, inner)
            for k in range(max(1, n - 1), n + 4):
                docs.append(build(kind, k, inner))
    # deep headers and dotted keys are not recursion: no limit but memory
    docs.append("[" + ".".join(["a"] * 3000) + "]\nx = 1")
    docs.append("[[" + ".".join(["a"] * 3000) + "]]\nx = 1")
    docs.append(".".join(["a"] * 3000) + " = 1")
    docs.append("x = " + "[" * 400 + "]" * 400)
    # many integers beyond i64 (no cap), and floats beyond f64
    docs.append("\n".join(f"k{i} = {10 ** 20 + i}" for i in range(800)))
    docs.append("x = [" + ", ".join(f"-{10 ** 25 + i}" for i in range(800)) + "]")
    docs.append("x = [" + ", ".join(["1e1000", "-1e1000", "1e309", "1.7976931348623159e308", "1e-1000", "0e1000"]) + "]")
    docs.append("x = [" + ", ".join(f"0x{'f' * 40}{i:x}" for i in range(500)) + "]")
    docs.append("x = " + "[" * 330 + "]" * 330)
    docs.append("x = " + "{a=" * 140 + "1" + "}" * 140)
    docs.append("a" + ".a" * 450 + " = 1")
    docs.append("[a]\n" + "\n".join(f"[a.b{i}]" for i in range(300)))
    return docs


def shallow_thresholds():
    """The same search at module level of a fresh interpreter: how deep a document nests when `loads` is called from <module>."""
    probe = (
        "import tomllib, json\n"
        "KINDS=%r\nINNER=%r\n" % (KINDS, ["", "1", '"s"', "1979-05-27"])
        + inspect.getsource(build)
        + "out={}\n"
        + "for kind in KINDS:\n"
        + "  for inner in INNER:\n"
        + "    lo, hi = 1, 1200\n"
        + "    while lo < hi:\n"
        + "      mid = (lo + hi + 1) // 2\n"
        + "      try:\n"
        + "        tomllib.loads(build(kind, mid, inner))\n"
        + "        ok = True\n"
        + "      except RecursionError:\n"
        + "        ok = False\n"
        + "      except Exception:\n"
        + "        ok = True\n"
        + "      if ok:\n"
        + "        lo = mid\n"
        + "      else:\n"
        + "        hi = mid - 1\n"
        + "    out[kind + '|' + inner] = lo\n"
        + "print(json.dumps(out))\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def main():
    rng = random.Random(20261207)
    # Offsets are cached in tomllib (lru_cache): warm them, so every offset of the data is a cache hit (a miss costs
    # a Python frame, which only the recursion probes at the very limit could tell).
    for off in ["Z", "+00:00", "-00:00", "+01:00", "-07:00", "+05:30", "+23:59", "-23:59", "+01:30", "-01:00"]:
        tomllib.loads(f"a = 1979-05-27T07:32:00{off}")

    seeds = vector_documents()
    base = [s for s in EDGE + BIG_ESCAPES + NUM_ODD + DATE_ODD + KEYS_UNICODE + POSITIONS]
    docs = list(base) + seeds
    valid_seeds = []
    for s in seeds + base:
        try:
            tomllib.loads(s)
            valid_seeds.append(s)
        except (tomllib.TOMLDecodeError, RecursionError, ValueError):
            pass
    seeds = sorted(set(seeds))
    for s in seeds:
        for _ in range(3):
            m = s
            for _ in range(rng.choice([1, 1, 2, 3])):
                m = mutate(rng, m)
            docs.append(m)
    for s in valid_seeds:
        if len(s) < 300:
            m = s
            for _ in range(rng.choice([1, 1, 2])):
                m = mutate(rng, m)
            docs.append(m)
    for _ in range(1800):
        docs.append(random_document(rng))
    for _ in range(1000):
        m = random_document(rng)
        for _ in range(rng.choice([1, 1, 2])):
            m = mutate(rng, m)
        docs.append(m)
    docs += recursion_documents()
    # truncation of some vector specs at several points
    for s in seeds[:12]:
        for cut in range(0, len(s), max(1, len(s) // 20)):
            docs.append(s[:cut])

    seen, cases, skipped = set(), [], 0
    for d in docs:
        if d in seen or any(0xD800 <= ord(c) <= 0xDFFF for c in d):
            continue
        seen.add(d)
        c = run(d)
        if c is None:
            skipped += 1
        else:
            cases.append(c)
    doc = {
        "python": "3.12.3",
        "generator": "gen_python_tomllib.py",
        "caller_frames": run_frames(),
        "shallow": shallow_thresholds(),
        "cases": cases,
    }
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=True, separators=(",", ": "))
        f.write("\n")
    ok = sum(1 for c in cases if "ok" in c)
    kinds = {}
    for c in cases:
        if "err" in c:
            kinds[c["err"][0]] = kinds.get(c["err"][0], 0) + 1
    print(f"{len(cases)} cases ({ok} ok, errors {kinds}), {skipped} skipped, caller_frames {doc['caller_frames']}", file=sys.stderr)


if __name__ == "__main__":
    main()
