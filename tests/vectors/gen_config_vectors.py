"""Stage 2c vectors for the Rust `ampi-bridge` config (and the store's DDL): config_cases.json and store_ddl.json,
recorded by calling today's `assistant_bridge.config.load_config` and `store`/`watch.db` modules.

    uv run --python 3.12.3 python tests/vectors/gen_config_vectors.py

Python 3.12.3 only (the server's), like every vector generator here. `test_config_vectors.py` regenerates in memory and
compares with the stored files.

A case: {name, toml | bytes_b64 | no_file | config_is_dir, env, files, dirs, symlinks, config_arg, output}. The files are
made in a fresh directory (the config is `<dir>/config.toml`, HOME is `<dir>/home`, the working directory is `<dir>`);
every string in the output has the directory replaced by `<dir>`. The output is
{"ok": <normalised Config>} | {"error": text} (a ConfigError) | {"crash": exception class name} (any other exception:
Python's traceback, exit status 1). `rust_output` replaces `output` for the Rust test where the Rust types cannot hold
what Python accepts (integers beyond 64 bits); each such case is listed in the Rust notes.
"""

from __future__ import annotations

import sys

if sys.version_info[:3] != (3, 12, 3):
    if __name__ == "__main__":
        sys.exit(f"gen_config_vectors.py must run on Python 3.12.3 (this is {sys.version.split()[0]}): "
                 "vectors are generated only by the server's Python")

import base64
import json
import os
import tempfile
import unicodedata
from pathlib import Path

from vectorlib import GENERATOR as _G  # noqa: F401  (keeps the import path honest)
from vectorlib import HERE, PYTHON

from assistant_bridge import config as cfg
from assistant_bridge import store as bridge_store
from assistant_bridge.watch import db as watch_db

TOKEN_ENV = "MAIN_BOT_TOKEN"
HEAD = f'[[profiles]]\nname = "main"\nbot_token_env = "{TOKEN_ENV}"\nowner_ids = [123456]\n'
ENV = {TOKEN_ENV: "111:aaa"}
GENERATOR_NAME = "tests/vectors/gen_config_vectors.py"


def prof(extra: str = "", name: str = "main", env: str = TOKEN_ENV, owners: str = "[123456]") -> str:
    return f'[[profiles]]\nname = "{name}"\nbot_token_env = "{env}"\nowner_ids = {owners}\n{extra}'


def group(extra: str) -> str:
    return f"[[profiles.groups]]\n{extra}\n"


def watcher(extra: str) -> str:
    return f"[[profiles.watchers]]\n{extra}\n"


CASES: list[dict] = []


def case(name: str, toml: str | None = None, *, env: dict | None = None, files: dict | None = None, dirs=(),
         symlinks: dict | None = None, raw: bytes | None = None, config_arg: str | None = None, no_file=False,
         config_is_dir=False, rust=None, top: str = "") -> None:
    c: dict = {"name": name, "env": ENV if env is None else env}
    if raw is not None:
        c["bytes_b64"] = base64.b64encode(raw).decode()
    elif toml is not None:
        c["toml"] = top + toml
    if no_file:
        c["no_file"] = True
    if config_is_dir:
        c["config_is_dir"] = True
    if files:
        c["files"] = files
    if dirs:
        c["dirs"] = list(dirs)
    if symlinks:
        c["symlinks"] = symlinks
    if config_arg:
        c["config_arg"] = config_arg
    if rust is not None:
        c["rust_patch"] = rust
    CASES.append(c)


# ---------------------------------------------------------------------------------------------------- valid configs
case("minimal", HEAD)
case("unknown keys are ignored", 'surprise = 1\n[extra]\nx = 1\n' + HEAD.replace('owner_ids', 'future = true\nowner_ids'))
case("crlf line endings", HEAD.replace("\n", "\r\n"))
case("owner ids sorted and unique", prof(owners="[30, 5, 5, -7]"))
case("name with a trailing newline is accepted (re.match with $)", prof(name="main\\n").replace('name = "main\\n"', 'name = "main\\n"'))
case("name of 32 characters", prof(name="a" * 32))
case("name of 33 characters", prof(name="a" * 33))
case("name starting with a dash", prof(name="-x"))
case("name with an uppercase letter", prof(name="Main"))
case("token is stripped", HEAD, env={TOKEN_ENV: "  222:bbb \n\t"})
case("two profiles", prof() + prof(name="other", env="OTHER", owners="[9]"), env={TOKEN_ENV: "1:a", "OTHER": "2:b"})
case("full", """\
claude_command = ["claude", "--verbose"]
db_path = "state/x.sqlite3"
max_concurrent_runs = 4
run_timeout_seconds = 600
telegram_api = "https://tg.example.org:8443/api"

[tools]
socket = "/run/t.sock"
tg_reader_socket = ""
approvals = true
pkg_socket = ""

""" + prof("""model = "opus"
workspace = "ws"
allowed_tools = ["Read", "Bash(todoist:*)"]
extra_args = ["--model=x", "-v"]
timezone = "Europe/Athens"
ask_permissions = true
""") + group('chat_id = -100123\nname = "family"\nbatch_seconds = 2.5\nfresh_session = false')
     + group('chat_id = -42\nname = "work"') + watcher('name = "mail"\nkind = "gmail"\nquery = "  is:unread  "\nevery_minutes = 15')
     + watcher('name = "morning"\nkind = "schedule"\nat = ["07:30", "18:00"]\ndays = ["Mon", "wednesday", "FRI"]\nallowed_tools = []'),
     files={"cs.json": "{}"})
case("defaults of a missing tools table", HEAD)
case("tools table only approvals", HEAD + "\n[tools]\napprovals = true\n")
case("approvals with two owners", prof(owners="[1, 2]") + "\n[tools]\napprovals = true\n", top="")
case("approvals with two profiles and one owner", prof(owners="[1]") + prof(name="b", env="B", owners="[1]") + "\n[tools]\napprovals = true\n",
     env={TOKEN_ENV: "1:a", "B": "2:b"})
case("approvals with two profiles and two owners", prof(owners="[1]") + prof(name="b", env="B", owners="[2]") + "\n[tools]\napprovals = true\n",
     env={TOKEN_ENV: "1:a", "B": "2:b"})
case("tools approvals not a bool", HEAD + "\n[tools]\napprovals = 1\n")
case("tools socket not a string", HEAD + "\n[tools]\nsocket = 5\n")
case("tools is not a table", 'tools = "x"\n' + HEAD)
case("claude_command as a string", 'claude_command = "claude"\n' + HEAD)
case("claude_command empty", "claude_command = []\n" + HEAD)
case("claude_command not strings", "claude_command = [1]\n" + HEAD)
case("claude_command number", "claude_command = 3\n" + HEAD)
for flag in cfg.FORBIDDEN_FLAGS:
    case(f"forbidden flag {flag} in claude_command", f'claude_command = ["claude", "{flag}"]\n' + HEAD)
    case(f"forbidden flag {flag}=x in extra_args", prof(f'extra_args = ["{flag}=x"]'))
case("flag that only starts like a forbidden one", 'claude_command = ["claude", "--settings-extra", "--bare-x"]\n' + HEAD)
case("extra_args not a list", prof("extra_args = 5\n"))
case("extra_args as a string", prof('extra_args = "--model"\n'))

# paths
case("db_path absolute is not resolved", 'db_path = "/srv//data/./x/../y.sqlite3"\n' + HEAD)
case("db_path relative with dots", 'db_path = "a/./b//c/../d.db"\n' + HEAD)
case("db_path empty", 'db_path = ""\n' + HEAD)
case("db_path through a symlink", 'db_path = "link/x.db"\n' + HEAD, dirs=["real"], symlinks={"link": "real"})
case("db_path through a dangling symlink", 'db_path = "dang/x.db"\n' + HEAD, symlinks={"dang": "nowhere"})
case("db_path symlink loop", 'db_path = "loop/x.db"\n' + HEAD, symlinks={"loop": "loop"})
case("db_path with a tilde", 'db_path = "~/x.db"\n' + HEAD)
case("db_path with an unknown user tilde", 'db_path = "~no-such-user-here/x.db"\n' + HEAD)
case("db_path with a tilde in the middle", 'db_path = "a/~/x.db"\n' + HEAD)
case("db_path not a string", "db_path = 5\n" + HEAD)
case("db_path a list", "db_path = []\n" + HEAD)
case("db_path a date", "db_path = 2020-01-01\n" + HEAD)
case("db_path with a NUL", 'db_path = "a\\u0000b"\n' + HEAD)
case("workspace not a string", prof("workspace = 5\n"))
case("workspace not a string and allowed_tools wrong: the workspace TypeError comes first", prof("workspace = 5\nallowed_tools = 5\n"))
case("workspace absolute", prof('workspace = "/work//space/"\n'))
case("workspace default", HEAD)
case("claude_settings present", 'claude_settings = "cs.json"\n' + HEAD, files={"cs.json": "{}"})
case("claude_settings absolute", 'claude_settings = "{DIR}/cs.json"\n' + HEAD, files={"cs.json": "{}"})
case("claude_settings missing", 'claude_settings = "nope.json"\n' + HEAD)
case("claude_settings is a directory", 'claude_settings = "d"\n' + HEAD, dirs=["d"])
case("claude_settings empty", 'claude_settings = ""\n' + HEAD)
case("claude_settings not a string", "claude_settings = 5\n" + HEAD)
case("claude_settings through a symlink", 'claude_settings = "l.json"\n' + HEAD, files={"cs.json": "{}"}, symlinks={"l.json": "cs.json"})
case("config given by a relative path with dots", HEAD, config_arg="./sub/../config.toml", dirs=["sub"])
case("config given with a tilde", HEAD, config_arg="~/../config.toml", dirs=["home"])

# limits
for v in ("1", "2", "7", "1800"):
    case(f"max_concurrent_runs = {v}", f"max_concurrent_runs = {v}\n" + HEAD)
for v in ("0", "-1", "1.5", "true", '"2"', "[2]", "nan"):
    case(f"max_concurrent_runs = {v}", f"max_concurrent_runs = {v}\n" + HEAD)
case("run_timeout_seconds = 0", "run_timeout_seconds = 0\n" + HEAD)
case("run_timeout_seconds = 10", "run_timeout_seconds = 10\n" + HEAD)
case("run_timeout_seconds as a float", "run_timeout_seconds = 10.0\n" + HEAD)
case("max_concurrent_runs beyond 64 bits", "max_concurrent_runs = 1000000000000000000000000000000\n" + HEAD,
     rust={"max_concurrent_runs": 2**64 - 1})
case("max_concurrent_runs of 5000 digits (tomllib refuses it)", "max_concurrent_runs = " + "9" * 5000 + "\n" + HEAD)

# profiles
case("no profiles", "claude_command = ['claude']\n")
case("profiles is a table", '[profiles]\nname = "x"\n')
case("profiles is empty", "profiles = []\n")
case("profile is not a table", "profiles = [1]\n")
case("profile name missing", f'[[profiles]]\nbot_token_env = "{TOKEN_ENV}"\nowner_ids = [1]\n')
case("profile name not a string", f'[[profiles]]\nname = 5\nbot_token_env = "{TOKEN_ENV}"\nowner_ids = [1]\n')
case("second profile with a bad name", prof() + '[[profiles]]\nname = "Bad"\n')
case("duplicate profile name", prof() + prof(env="B", owners="[2]"), env={TOKEN_ENV: "1:a", "B": "2:b"})
case("bot_token_env missing", '[[profiles]]\nname = "main"\nowner_ids = [1]\n')
case("bot_token_env empty", prof(env=""))
case("bot_token_env not set", HEAD, env={})
case("bot_token_env blank", HEAD, env={TOKEN_ENV: " \t\n"})
case("two profiles with the same token", prof() + prof(name="b", env="B", owners="[2]"), env={TOKEN_ENV: "1:a", "B": " 1:a "})
case("owner_ids missing", f'[[profiles]]\nname = "main"\nbot_token_env = "{TOKEN_ENV}"\n')
for v in ("[]", "5", '["1"]', "[1, true]", "[1.5]", "[[1]]"):
    case(f"owner_ids = {v}", prof(owners=v))
case("owner_ids beyond 64 bits", prof(owners="[123456, 99999999999999999999999]"),
     rust={"error": "profile 'main': owner_ids must be a non-empty list of Telegram user IDs"})
case("model empty", prof('model = ""\n'))
case("model not a string", prof("model = 3\n"))
case("model set", prof('model = "sonnet"\n'))
case("allowed_tools not a list", prof("allowed_tools = 5\n"))
case("allowed_tools list with a number", prof('allowed_tools = ["Read", 1]\n'))
case("allowed_tools as a string", prof('allowed_tools = "Read"\n'))
case("allowed_tools empty", prof("allowed_tools = []\n"))
case("ask_permissions not a bool", prof('ask_permissions = "yes"\n'))
case("ask_permissions true", prof("ask_permissions = true\n"))

# time zones
for tz in ("UTC", "Europe/Athens", "America/New_York", "Asia/Kolkata", "Etc/GMT+5", "Zulu", "Europe/Zurich", "US/Pacific",
           "utc", "UTC ", "Mars/Olympus", "", ".", "..", "/etc/localtime", "../etc/passwd", "Europe//Athens", "Europe/",
           "Europe/../Europe/Athens", "europe/athens", "zone.tab", "tzdata.zi", "Europe/Athens\\u0000", "Europe/Athens\\n",
           "Local", "EST", "GMT0", "posixrules"):
    case(f"timezone {tz!r}", prof(f'timezone = "{tz}"\n'))
for v in ("5", "1.5", "true", "[1, 2]", "{ a = 1 }", "2020-01-01", "2020-01-01T10:00:00", "10:00:00", "inf", "nan", "-0.0", "[]", "[\"UTC\"]"):
    case(f"timezone = {v}", prof(f"timezone = {v}\n"))
case("timezone with a quote and non-ASCII in the message", prof('timezone = "Eu\\u00e9\\"\'x\\u200b"\n'))

# groups
G = 'chat_id = -100123\nname = "family"\n'
case("group minimal", prof(group(G)))
case("group batch 0", prof(group(G + "batch_seconds = 0")))
case("group batch 300", prof(group(G + "batch_seconds = 300")))
case("group batch 300.0", prof(group(G + "batch_seconds = 300.0")))
case("group batch 0.0", prof(group(G + "batch_seconds = 0.0")))
case("group batch -0.0", prof(group(G + "batch_seconds = -0.0")))
for v in ("301", "300.5", "-1", "-0.1", "nan", "inf", '"5"', "true", "[1]"):
    case(f"group batch_seconds = {v}", prof(group(G + f"batch_seconds = {v}")))
case("group fresh_session false", prof(group(G + "fresh_session = false")))
case("group fresh_session not a bool", prof(group(G + "fresh_session = 1")))
case("groups not a list", prof("groups = 5\n"))
case("groups is a table", prof("[profiles.groups]\nchat_id = -1\nname = 'x'\n"))
case("group not a table", prof("groups = [1]\n"))
for v in ("0", "5", "true", '"-5"', "-5.0", "[-1]"):
    case(f"group chat_id = {v}", prof(group(f'name = "g"\nchat_id = {v}')))
case("group chat_id missing", prof(group('name = "g"')))
case("group chat_id beyond 64 bits", prof(group('name = "g"\nchat_id = -99999999999999999999999')),
     rust={"error": "profile 'main' groups[0]: chat_id must be the group's (negative) Telegram chat ID"})
case("group name missing", prof(group("chat_id = -1")))
case("group name bad", prof(group('chat_id = -1\nname = "Bad Name"')))
case("group name with a trailing newline", prof(group('chat_id = -1\nname = "g\\n"')))
case("group name private", prof(group('chat_id = -1\nname = "private"')))
case("group name private with a newline", prof(group('chat_id = -1\nname = "private\\n"')))
case("group name watch-x", prof(group('chat_id = -1\nname = "watch-x"')))
case("group name watch", prof(group('chat_id = -1\nname = "watch"')))
case("group duplicate chat_id", prof(group('chat_id = -1\nname = "a"') + group('chat_id = -1\nname = "b"')))
case("group duplicate name", prof(group('chat_id = -1\nname = "a"') + group('chat_id = -2\nname = "a"')))
case("second group is bad", prof(group('chat_id = -1\nname = "a"') + group('chat_id = 5\nname = "b"')))
case("group error order: chat_id before name", prof(group('chat_id = 1\nname = "BAD"')))
case("group error order: name before batch", prof(group('chat_id = -1\nname = "BAD"\nbatch_seconds = 999')))
case("group error order: batch before fresh", prof(group('chat_id = -1\nname = "ok"\nbatch_seconds = 999\nfresh_session = 3')))
case("group error order: fresh before reserved name", prof(group('chat_id = -1\nname = "private"\nfresh_session = 3')))

# watchers
W = 'name = "w"\nkind = "gmail"\nquery = "is:unread"\n'
for kind in cfg.WATCHER_KINDS:
    if kind == "schedule":
        case("watcher schedule", prof(watcher('name = "w"\nkind = "schedule"\nat = ["09:00"]')))
    else:
        case(f"watcher {kind}", prof(watcher(f'name = "w"\nkind = "{kind}"\nquery = "q"')))
case("watcher kind unknown", prof(watcher('name = "w"\nkind = "rss"\nquery = "q"')))
case("watcher kind missing", prof(watcher('name = "w"\nquery = "q"')))
case("watcher kind a list", prof(watcher('name = "w"\nkind = ["gmail"]\nquery = "q"')))
case("watcher query blank", prof(watcher('name = "w"\nkind = "gmail"\nquery = " \\t\\u3000 "')))
case("watcher query stripped", prof(watcher('name = "w"\nkind = "gmail"\nquery = "\\u00a0q\\u2003"')))
case("watcher query missing", prof(watcher('name = "w"\nkind = "gmail"')))
case("watcher query not a string", prof(watcher('name = "w"\nkind = "gmail"\nquery = 5')))
case("watcher schedule without a query", prof(watcher('name = "w"\nkind = "schedule"\nat = ["00:00"]')))
case("watcher schedule with a query", prof(watcher('name = "w"\nkind = "schedule"\nquery = " x "\nat = ["23:59"]')))
case("watcher schedule query not a string", prof(watcher('name = "w"\nkind = "schedule"\nquery = 5\nat = ["23:59"]')))
for v in ("1", "1440", "1.0", "0.5", "1441", "0", "-5", "nan", "inf", '"10"', "true"):
    case(f"watcher every_minutes = {v}", prof(watcher(W + f"every_minutes = {v}")))
case("watcher at on a gmail watcher", prof(watcher(W + 'at = ["09:00"]')))
case("watcher days on a gmail watcher", prof(watcher(W + 'days = ["mon"]')))
case("watcher at empty on a gmail watcher", prof(watcher(W + "at = []")))
case("watcher allowed_tools", prof(watcher(W + 'allowed_tools = ["Read", "Bash(todoist:*)"]')))
case("watcher allowed_tools empty", prof(watcher(W + "allowed_tools = []")))
case("watcher allowed_tools as a string", prof(watcher(W + 'allowed_tools = "Read"')))
case("watcher allowed_tools wrong type", prof(watcher(W + "allowed_tools = 5")))
for b in ("Bash", "Bash(*)", "Bash(:*)", "Bash()", " Bash ", "\\u2003Bash\\u00a0", "Bash(todoist:*)", "bash", "Bash(*) "):
    case(f"watcher allowed_tools {b!r}", prof(watcher(W + f'allowed_tools = ["Read", "{b}"]')))
case("watcher allowed_tools as a bare Bash string", prof(watcher(W + 'allowed_tools = "Bash"')))
S = 'name = "w"\nkind = "schedule"\n'
case("schedule without at", prof(watcher(S)))
case("schedule at empty", prof(watcher(S + "at = []")))
case("schedule at as a string", prof(watcher(S + 'at = "07:05"')))
case("schedule at wrong type", prof(watcher(S + "at = [7]")))
for t in ("00:00", "23:59", "24:00", "7:05", "07:5", "07:60", "07:05 ", " 07:05", "07:05\\n", "07-05", "0705", "\\uff10\\uff17:\\uff10\\uff15",
          "\\u0967\\u0968:\\u0966\\u0966", "2\\u0663:59", "19:\\u0665\\u0669", "ab:cd", "", "07:05:00", "\\u00e9"):
    case(f"schedule time {t!r}", prof(watcher(S + f'at = ["{t}"]')))
case("schedule second time bad", prof(watcher(S + 'at = ["07:05", "7:05"]')))
for d in ('["mon"]', '["Mon", "TUESDAY", "wed", "Thursday"]', '"fri"', '["sat", "sun"]', '[]', '["moo"]', '["mo"]', '["m"]', '[""]',
          '["\\u0130ri"]', '["MON\\u0130"]', '["mon", "xyz"]', "[1]", "5", '["\\u212a"]', '["F\\u0072i"]', '"monday"', '["MON "]'):
    case(f"schedule days {d}", prof(watcher(S + f"at = ['08:00']\ndays = {d}")))
case("watcher name bad", prof(watcher('name = "W"\nkind = "gmail"\nquery = "q"')))
case("watcher name with a trailing newline", prof(watcher('name = "w\\n"\nkind = "gmail"\nquery = "q"')))
case("watcher name missing", prof(watcher('kind = "gmail"\nquery = "q"')))
case("watcher not a table", prof("watchers = [1]\n"))
case("watchers not a list", prof("watchers = 1\n"))
case("watchers is a table", prof("[profiles.watchers]\nname = 'x'\n"))
case("watcher duplicate name", prof(watcher(W) + watcher(W)))
case("watcher same name as a group is fine", prof(group('chat_id = -1\nname = "w"') + watcher(W)))
case("watcher error order: kind before query", prof(watcher('name = "w"\nkind = "x"\nquery = 5')))
case("watcher error order: query before every", prof(watcher('name = "w"\nkind = "gmail"\nquery = " "\nevery_minutes = 0')))
case("watcher error order: every before at/days", prof(watcher(W + 'every_minutes = 0\nat = ["09:00"]')))
case("watcher error order: at/days before allowed_tools", prof(watcher(W + 'at = []\nallowed_tools = 5')))
case("watcher error order: allowed_tools before at", prof(watcher(S + 'allowed_tools = ["Bash"]')))
case("watcher error order: at before days", prof(watcher(S + 'at = []\ndays = 5')))
case("watcher error order: bad time before days", prof(watcher(S + 'at = ["x"]\ndays = 5')))
case("watcher error order: days before duplicate", prof(watcher(S + 'at = ["09:00"]') + watcher(S + 'at = ["09:00"]\ndays = ["x"]')))
case("watchers in two profiles with the same name", prof(watcher(W)) + prof(watcher(W), name="b", env="B", owners="[2]"), env={TOKEN_ENV: "1:a", "B": "2:b"})

# profile error order
case("order: name before token", prof(name="Bad", env="NOPE"))
case("order: token before owners", prof(owners="5", env="NOPE"))
case("order: owners before model", prof("model = 5\n", owners="[]"))
case("order: model before extra_args", prof('model = 5\nextra_args = ["--bare"]\n'))
case("order: extra_args before groups", prof('extra_args = ["--bare"]\ngroups = 5\n'))
case("order: groups before watchers", prof("groups = 5\nwatchers = 5\n"))
case("order: watchers before timezone", prof('watchers = 5\ntimezone = "x"\n'))
case("order: timezone before ask_permissions", prof('timezone = "x"\nask_permissions = 5\n'))
case("order: second profile fails before the tools table", prof() + '[[profiles]]\nname = "x"\n' + "\n[tools]\napprovals = 5\n")
case("order: profiles before db_path crash", "db_path = 5\n" + prof(owners="[]"))
case("order: db_path crash before max_concurrent_runs", "db_path = 5\nmax_concurrent_runs = 0\n" + HEAD)
case("order: max_concurrent_runs before run_timeout", "max_concurrent_runs = 0\nrun_timeout_seconds = 0\n" + HEAD)
case("order: run_timeout before claude_settings", "run_timeout_seconds = 0\nclaude_settings = 5\n" + HEAD)
case("order: claude_settings before telegram_api", "claude_settings = 5\ntelegram_api = 5\n" + HEAD)
case("order: tools approvals check before db_path", "db_path = 5\n" + prof(owners="[1, 2]") + "\n[tools]\napprovals = true\n")
case("order: claude_command before profiles", 'claude_command = []\n')

# telegram_api
for u in ("https://api.telegram.org", "https://api.telegram.org/", "https://tg.example.org:8443", "https://tg.example.org:8443/x/y",
          "https://127.0.0.1:1", "https://[::1]:8443/api", "https://[::1]", "https://[fe80::1%25eth0]:9", "https://[fe80::1%eth0]",
          "https://[fe80::1%]", "https://[fe80::1%a%b]", "https://[v1.fe]", "https://[vzz.x]", "https://[v1.]", "https://[1.2.3.4]", "https://[::ffff:1.2.3.4]",
          "https://[::ffff:01.2.3.4]", "https://[1::2::3]", "https://[12345::]", "https://[:::]", "https://[]", "https://[abc]", "https://[::1",
          "https://::1]", "https://host]", "https://[::1]x", "https://[::1]:80:90",
          "https://host:0", "https://host:65535", "https://host:65536", "https://host:99999999999999999999", "https://host:x", "https://host:+80",
          "https://host: 80", "https://host:\\uff18\\uff10", "https://host:", "https://host:/x", "https://:80", "https://", "https:///x",
          "https://host?", "https://host#", "https://host/?", "https://host/#", "https://host?a=1", "https://host#f", "https://host/p?x#y",
          "https://u@host", "https://u:p@host", "https://@host", "https://:@host", "https://host@", "https://a@b@host",
          "https://host/a b", "https://host/a\\tb", "https://host/a\\nb", "https://host/\\u00a0", "https://host/\\u2003", "https://ho st",
          "https://host\\n", "https://\\nhost", "https://ho\\tst", "https://ho\\nst/x", "https://host/\\u0085", "https://host/\\u001f", "https://host/\\u001c",
          "https://H\\u00d6ST.example", "https://caf\\u00e9.example/x", "https://host\\uff0fx", "https://host\\uff20x", "https://a\\uff1ab", "https://host\\u2100",
          "https://host\\ufe5f", "https://host\\u2047", "https://host\\u2a74", "https://host\\u212a", "https://\\u2460.example", "https://host/\\uff0f",
          "http://api.telegram.org", "HTTPS://api.telegram.org", "https:/api.telegram.org", "https:api.telegram.org", "https//x", "ftp://x", "api.telegram.org",
          "", " https://x", "https:// x", "https://x /", "https://%41.example", "https://host%", "https://host/%zz", "https://0x7f.1", "https://1.2.3",
          "https://-.example", "https://exa mple", "https://a..b", "https://a/b/../c", "https://host\\\\x", "https://host/x;y=1", "https://host\\u0000"):
    case(f"telegram_api {u!r}", f'telegram_api = "{u}"\n' + HEAD)
for v in ("5", "true", "[1]", "1.5", "2020-01-01"):
    case(f"telegram_api = {v}", f"telegram_api = {v}\n" + HEAD)

# the file itself
case("config file missing", no_file=True)
case("config path is a directory", config_is_dir=True)
case("empty file", "")
case("toml error", "this is [not toml")
case("toml error at the end of the document", 'a = "x')
case("toml error: duplicate key", "a = 1\na = 2\n")
case("toml error: bad escape on line 3", 'a = 1\nb = 2\nc = "\\q"\n')
case("toml error: non-ASCII before the error", 'caf\\u00e9 = "\\u00e9"\n=\n'.replace("\\u00e9", "\u00e9"))
case("toml error: unicode in a key", '\u00e9\u00e9 = \n')
case("toml: nan and inf are floats", "x = inf\ny = nan\n" + HEAD)
case("toml error: control character in a string", 'a = "\\u0001"\n'.replace("\\u0001", "\x01"))
case("invalid UTF-8", raw=b'a = "\xff"\n')
case("UTF-8 BOM", raw=b"\xef\xbb\xbf" + HEAD.encode())
case("UTF-8 with a lone continuation byte after valid text", raw=HEAD.encode() + b"# \x80\n")
case("a very deep array (RecursionError in tomllib)", "x = " + "[" * 2000 + "]" * 2000 + "\n" + HEAD)
case("UTF-16 file", raw=HEAD.encode("utf-16"))
case("TOML 1.1 syntax is refused as 1.0 (newline in an inline table)", 'x = {\n a = 1,\n}\n' + HEAD)
case("datetime values elsewhere are fine", "when = 1979-05-27T07:32:00Z\n" + HEAD)
case("config as a symlink", HEAD, symlinks={"link.toml": "config.toml"}, config_arg="link.toml")


# ---------------------------------------------------------------------------------------------------- the runner
def norm(c: cfg.Config) -> dict:
    return {
        "claude_command": list(c.claude_command),
        "db_path": str(c.db_path),
        "max_concurrent_runs": c.max_concurrent_runs,
        "run_timeout_seconds": c.run_timeout_seconds,
        "profiles": [{
            "name": p.name, "bot_token_env": p.bot_token_env, "bot_token": p.bot_token,
            "owner_ids": sorted(p.owner_ids), "workspace": str(p.workspace), "model": p.model,
            "allowed_tools": list(p.allowed_tools), "extra_args": list(p.extra_args),
            "groups": [{"chat_id": g.chat_id, "name": g.name, "batch_seconds": g.batch_seconds,
                        "fresh_session": g.fresh_session} for g in p.groups],
            "watchers": [{"name": w.name, "kind": w.kind, "query": w.query, "every_minutes": w.every_minutes,
                          "at": list(w.at), "days": list(w.days),
                          "allowed_tools": None if w.allowed_tools is None else list(w.allowed_tools)} for w in p.watchers],
            "timezone": p.timezone, "ask_permissions": p.ask_permissions, "owner_chat_id": p.owner_chat_id,
        } for p in c.profiles],
        "tools": {"socket": c.tools.socket, "tg_reader_socket": c.tools.tg_reader_socket,
                  "approvals": c.tools.approvals, "pkg_socket": c.tools.pkg_socket},
        "claude_settings": None if c.claude_settings is None else str(c.claude_settings),
        "telegram_api": c.telegram_api,
    }


def scrub(v, real: str):
    if isinstance(v, str):
        return v.replace(real, "<dir>")
    if isinstance(v, list):
        return [scrub(x, real) for x in v]
    if isinstance(v, dict):
        return {k: scrub(x, real) for k, x in v.items()}
    return v


def materialise(c: dict, root: Path) -> Path:
    """Builds the case's files under `root`; returns the config path to pass."""
    (root / "home").mkdir()
    for d in c.get("dirs", []):
        (root / d).mkdir(parents=True, exist_ok=True)
    for rel, text in c.get("files", {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    path = root / "config.toml"
    if c.get("config_is_dir"):
        path.mkdir()
    elif c.get("no_file"):
        pass
    elif "bytes_b64" in c:
        path.write_bytes(base64.b64decode(c["bytes_b64"]))
    else:
        path.write_text(c["toml"].replace("{DIR}", str(root.resolve())), encoding="utf-8", newline="")
    for rel, target in c.get("symlinks", {}).items():
        os.symlink(target, root / rel)
    return path


def run_case(c: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="ampi-cfg-") as tmp:
        root = Path(tmp).resolve()
        path = materialise(c, root)
        arg = c.get("config_arg") or str(path)
        old_cwd, old_home = os.getcwd(), os.environ.get("HOME")
        os.chdir(root)
        os.environ["HOME"] = str(root / "home")
        try:
            try:
                out: dict = {"ok": norm(cfg.load_config(arg, c["env"]))}
            except cfg.ConfigError as e:
                out = {"error": str(e)}
            except Exception as e:  # noqa: BLE001 - Python's traceback and exit status 1
                out = {"crash": type(e).__name__}
        finally:
            os.chdir(old_cwd)
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
        return scrub(out, str(root))


def nfkc_chars() -> list[int]:
    out = []
    for cp in range(0x80, 0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        if any(x in unicodedata.normalize("NFKC", chr(cp)) for x in "/?#@:"):
            out.append(cp)
    return out


def doc() -> dict:
    cases = []
    for c in CASES:
        c = dict(c)
        out = run_case(c)
        rust = c.pop("rust_patch", None)
        entry = {**c, "output": out}
        if rust is not None:
            entry["rust_output"] = rust if "error" in rust else {"ok": {**out["ok"], **rust}}
        cases.append(entry)
    return {"python": PYTHON, "generator": GENERATOR_NAME, "unidata": unicodedata.unidata_version,
            "nfkc_netloc_chars": nfkc_chars(),
            "note": "see the module docstring of gen_config_vectors.py for the case format", "cases": cases}


def ddl_doc() -> dict:
    return {"python": PYTHON, "generator": GENERATOR_NAME,
            "note": "the CREATE statements the Python store and WatchDB execute, verbatim",
            "store": bridge_store._SCHEMA, "watch": watch_db.SCHEMA}


def dumps(d: dict) -> str:
    return json.dumps(d, indent=1, ensure_ascii=True) + "\n"


def main() -> None:
    d = doc()
    (HERE / "config_cases.json").write_text(dumps(d), encoding="utf-8", newline="\n")
    (HERE / "store_ddl.json").write_text(dumps(ddl_doc()), encoding="utf-8", newline="\n")
    kinds = {"ok": 0, "error": 0, "crash": 0}
    for c in d["cases"]:
        kinds[next(iter(c["output"]))] += 1
    print(f"config_cases.json: {len(d['cases'])} cases {kinds}; store_ddl.json")


if __name__ == "__main__":
    main()
