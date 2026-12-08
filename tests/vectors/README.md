# tests/vectors: derived-value vectors and database contracts (stage 0)

What a Rust port must reproduce byte for byte: values the Python code derives and then stores or compares
(hashes, identities, origins, keys, rendered text, JSON column text), and the structure of every SQLite file.
Design: `docs/rust/stage0-contract-harness.md` (section 11 overrides the earlier sections).

## The rule

**Vector files are generated only by Python 3.12.3, the server's Python.** `gen_vectors.py` exits with an error on any
other version. The tests (`test_vectors.py` and the rest) run on any Python 3.11 or later and **fail on a
difference; there are no version skips** (R13). The Rust side reads the same files and must produce the same
outputs; it never regenerates them.

## Regenerate (WSL, Python 3.12.3)

```
wsl -e bash -c "cd /mnt/c/Users/AL/Projects/Claude-assistant/.worktrees/stage0 && UV_PROJECT_ENVIRONMENT=\$HOME/.venvs/ampi-stage0 UV_LINK_MODE=copy ~/.local/bin/uv run --python 3.12.3 python tests/vectors/gen_vectors.py"
```

(Replace the folder with your checkout; the venv lives outside the repo.) It rewrites every `*.json` here, `schemas/*.json`
and `json_columns.json`. Regenerating on 3.12.3 with unchanged code leaves the files byte-identical.

Run the tests: `uv run pytest -q tests/vectors` (Windows, any Python) or
`wsl -e bash -c "~/wsl-test.sh <checkout under /mnt/c> -q tests/vectors"` (Linux, 3.12.3).

## Files

| file | what |
|---|---|
| `vectorlib.py` | every vector's inputs and the runner that computes its output from today's code (shared by the generator and the tests) |
| `gen_vectors.py` | writes all generated files; refuses to run unless Python is 3.12.3 |
| `test_vectors.py` | re-runs every stored case on the current Python; fails on any difference or a stale file |
| `trigger_identity.json` | `watch_spec.trigger_identity` (type + source, `time.at` adds `at` and `days`) |
| `snapshot_hash.json` | `watch_spec.snapshot_hash`; files are base64, order, non-ASCII paths and code-point order cases |
| `origins.json` | watcher origin strings (`watcher:<profile>/<name>@<hash12>[#<step>]`), `keeper.ORIGIN_RE`, `parse_origin`, and the daemon's own `runs.register` origin check (the real handler, on a fake `/proc`) |
| `idem_keys.json` | the `watch.run` request the pipeline sends (idem key `<run_id>:<step>[:<sub>]`), and the shape of a run id (regex in the file; clock fixed; the random part is never compared) |
| `text_hashes.json` | `store.text_hash`, `ops_telegram.text_hash`, `tg_reader.writer.message_hash`, `vault.entry_rev`, `ops_social_session._hash`, `social_dm.inbox_key` |
| `text_render.json` | `text.markdown_to_html` (with and without links) and `text.split_markdown` (the message splitter) |
| `spec_starter.json` | `watch_spec.parse` of valid documents (name, triggers, steps, limits, hash, manifest, risk) and refused ones with the first error text |
| `gen_watch_spec_vectors.py`, `watch_spec_vectors.py` | stage 2a ("contract tests first", for the Rust `watch-spec` and `pyjson` crates): every family's inputs and runners, the generator (3.12.3 only; `uv run --python 3.12.3 python tests/vectors/gen_watch_spec_vectors.py`) and the helpers that write the files. Case format `{input, output}` or `{input, error[, error_type]}`; files in an input are text, `{"b64"}` or `{"fill", "n"}` |
| `test_watch_spec_vectors.py` | recomputes every stage 2a file with today's Python; pins the inline engine/pipeline/server rules the vectors mirror. Windows (newer Python): TOML 1.0-only cases and Python-internal error texts (TypeError, JSONDecodeError) are not compared, and the Unicode tables are skipped when `unidata_version` differs |
| `watch_spec_parse.json` | `parse` over valid and refused documents: every refusal text reachable in parse, snapshot, trigger, step, declared-action, schema, `when` and social-shape checks, hostile text (NUL, RTL, combining, astral, `\s`/`\d` Unicode), size limits |
| `watch_spec_check_path.json`, `watch_spec_check_snapshot.json`, `watch_spec_snapshot_hash.json` | `check_path` (error text embeds `repr`), `check_snapshot` (order of checks, limits, UTF-8), `snapshot_hash` (separators, code-point order, size limits) |
| `watch_spec_trigger_identity.json` | `trigger_identity` incl. non-ASCII, key order, float/big-int sources, KeyError/TypeError crashes |
| `watch_spec_render.json`, `watch_spec_condition.json` | `render`, `lookup`, `refs_in`, `has_template`; `check_when`, `condition` (Python equality quirks). Shared context in the header |
| `watch_spec_manifest.json`, `watch_spec_risk.json` | `manifest`, `risk`, `grant_list`, `describe`, `trigger_text`; `risk`/`is_write`/`route_allowed` on hand-built entries |
| `watch_spec_output.json` | `check_schema`, `check_output`, `schema_prompt`, `pipeline._json_from_text`, `json_schema_for` |
| `watch_spec_agent_tools.json`, `watch_spec_acting.json`, `watch_spec_retry.json` | which tools an agent step may use and which count as acting; the transient/refused regexes, `_failure`, `_kept_error` and the rule that a failed run with `actions > 0` is never retried |
| `watch_spec_tables.json`, `watch_spec_pyjson.json` | the constant tables of `watch_spec.py`; `json.loads`/`dumps` reference values (big ints, float repr, NaN, surrogates) |
| `watch_spec_permissions.json` | the part of `permissions.py` the watcher rules mirror: `OUTSIDE_TOOLS`, `MAX_ROLE`, `watcher_scope`, `topic_scope` |
| `gen_decode.py`, `decode_vectors.py` | stage 2b (S16, `channel-telegram::decode` and the bot logic): Telegram update JSON run through today's `bot.py` helpers; every family's inputs and runners, and the generator (3.12.3 only; `uv run --python 3.12.3 python tests/vectors/gen_decode.py`, run it from `tests/vectors` with `PYTHONPATH=src:tests/vectors` if you use a venv directly). The bot is built through today's APIs (Profile, Group, `Store(":memory:")`, ProfileBot) with only the Bot API (a recording stub), the `_cmd_*` handlers, `_process`, the timers and `datetime.now()` replaced. Case format `{input, output}`; a value today's code crashes on is `{"error": "<class>"}` in its place (the Rust test skips those) |
| `test_decode_vectors.py` | recomputes every `decode_*.json` with today's Python; pins that the scrub keeps lengths, that the `reply` facts agree with `_tagged`, the constants (`DASH_KEY`, `MAX_DOWNLOAD_BYTES`, `DEVICE_QUIET`) and the GIF double file. Python-internal exception texts and the `fromtimestamp` range are exact on 3.12 only |
| `decode_route.json`, `decode_command.json`, `decode_scrub.json` | `ProfileBot.handle_message` over a list of messages (commands, `_process` and the timers recorded): who is dropped, the conversation key (`message_thread_id` only when `is_topic_message`), groups, protected chats (queued with `_protected`), group upgrades (settings moved), the command split (`/cmd@bot args`, `/persona` and `/topic` keep their lines, forwards are not commands) and the dashboard-key scrub (`wire` carries Telegram's escapes) |
| `decode_facts.json`, `decode_for_ampi.json` | `_forward_note` (every origin kind, dates), `_hidden_links`, `_from_others`, `_withheld_forward` (stored social texts), `_tagged` (UTF-16 mention offsets, `text_mention`, topic roots) and the reply facts of the neutral `Quote`; `_for_ampi` on batches |
| `decode_prompt.json`, `decode_attachments.json` | `_build_prompt` (quotes, withheld forwards, location and contact lines from float/int/None, links, attachment notes) and `_save_attachments` (the specs in field order, the GIF double file, names, `file_size or 0`, the 20 MB note, voice transcripts) against a stub api that records `get_file`/`download_file` |
| `decode_press.json`, `decode_quiet.json` | `handle_callback`'s dispatch by prefix (and a press without `message`); `_already_running` and `_typed_on_ampis_phone` (the device-quiet predicates) with the answers and notes they send |
| `decode_safe_name.json`, `decode_message_time.json`, `decode_join_items.json` | `_safe_name`, `chatlog.message_time` (non-integer dates, range errors) and `_join_items` |
| `gen_watch_engine_vectors.py`, `watch_engine_vectors.py` | stage 2e-A1 (groups E1-E3, for the Rust port of triggers, pipeline helpers and failure classification): every family's cases and runners, and the generator (3.12.3 only; `uv run --python 3.12.3 python tests/vectors/gen_watch_engine_vectors.py`; needs IANA tzdata). Case format `{id, why, input, output}` or `{id, why, input, error, error_type}`; inputs may use `{"$ids": [prefix, n]}`, `{"$fill": [text, n]}` and `{"$float": "nan"}`; output floats nan/inf are `{"$float": ...}` |
| `test_watch_engine_vectors.py` | recomputes every case of the five files below with today's Python and checks the stored ids, reasons and inputs are current. Python-internal exception texts are exact on 3.12 only |
| `watch_triggers.json` | `triggers._fresh` (dedupe, cap, SEEN_MAX), `_filter_lines` (whitespace, splitlines, `re.I` Unicode folds, bad patterns), `describe_item`, and the module constants (caps, LATE_LIMIT, IO_MAX, TRANSIENT/REFUSED patterns and flags, retry delays) |
| `watch_time.json` | `_every` (float division and `int()` truncation, missed ticks, naive/aware crashes), `_at` (LATE_LIMIT edges, days filters, slot text forms, leap day, midnight, `zone()`), and sweeps around both DST changes of 2026 for Europe/Nicosia, Europe/Athens, Europe/Berlin, America/New_York, Asia/Kolkata (control) and Australia/Adelaide: chained states and independent states. `why` says where instant arithmetic would differ from Python's wall-clock compare |
| `watch_poll.json` | `triggers.poll` of every trigger kind with scripted `ask` / `ask_tg` / `browse` answers: the exact requests sent, the result or the error text |
| `watch_pipeline.json` | `_clip`, `untrusted` (token pinned), `_json_from_text`, `json_schema_for` (over `watch_spec.check_schema`), `_unlink`, `_defang`, `STRUCTURED_SYSTEM` and `AGENT_SYSTEM` (verbatim and formatted) |
| `watch_failure.json` | `WatchEngine._failure`, `_kept_error`, `TRANSIENT` and `REFUSED` (match, span) on realistic and near-miss error texts under every step prefix, and the retry rule |
| `py_regex_inventory.json` | every `re.*` call in `watch_spec.py` and `src/assistant_bridge/**` found with `ast` (file, line, pattern, flags, method, uses of compiled names) |
| `py_regex_probes.json` | each constant pattern of `watch_spec.py` and each match/search/fullmatch pattern in the bridge run over probe strings (`$` before a trailing newline, Unicode digits, Kelvin sign) |
| `py_unicode_tables.json` | range-encoded Python 3.12.3 (Unicode 15.0.0) tables: re `\w \s \d`, `isspace`, `strip`, `splitlines`, `isalpha/isdigit/...`, categories Cc/Cf/Cs/Co/Cn/Mn/Mc/Me/Zs/Zl/Zp, `lower()` specials, `re.I` ASCII folds |
| `json_text.json` | R1: the exact `json.dumps` text each writer stores in a JSON column, read back raw from SQLite |
| `bridge_claude_args.json` | the exact `--append-system-prompt` text (private, private with permissions, group, watcher agent step, social mode) and the `--mcp-config` / `--permission-prompt-tool` of a claude run (social: also its allowed and denied tools, extra environment and origin); interpreter, socket folder and run token normalised (`tests/contract/bridge_util.py: golden_args, observed_args`) |
| `gen_claude_argv.py`, `claude_vectors.py` | stage 2c group B (the Rust runner and the bot's claude setup): every family's inputs and runners, and the generator (3.12.3 only; `uv run --python 3.12.3 python tests/vectors/gen_claude_argv.py`, with `PYTHONPATH=src:tests/vectors` if you use a venv directly). It never touches `bridge_claude_args.json`. Real functions are called; only `asyncio.create_subprocess_exec` (a fake child process), `os.environ` and `sys.executable` (normalised to `<python>`) are replaced. Case format as the decode vectors |
| `test_claude_vectors.py` | recomputes every `claude_*.json` with today's Python and pins their shape (argv prefix and suffix, the retry changes only the session flag, the social argv text, constants) |
| `claude_argv.json`, `claude_scope_tools.json`, `claude_mcp_setup.json` | B1: `build_args` over 38 scenarios (the whole argv: tools, setting sources, system prompt, JSON schema, `watchers_edit`, `extra_denied`, model, resume vs new, settings file, the permission and social `--mcp-config`); `scope_tools` (edit rules become `Edit(./**)`); `PermissionBroker.mcp_setup` (the `--mcp-config` text byte for byte, `MCP_TOOL_TIMEOUT`) |
| `claude_run_turn.json`, `claude_parse_output.json`, `claude_clean_env.json` | B1: `ClaudeRunner.run_turn` against a fake child (spawn argv, cwd, environment with `AMPI_ORIGIN`, the prompt on stdin, `on_spawn`/`on_exit`, the retry on "no conversation found" / "already in use", the timeout, terminate then kill, cancel, the spawn failing); `parse_output` (38 cases, incl. the quirk that a non-zero exit with subtype `success` reports `success`); `clean_env` |
| `claude_social.json` | B2: `social_setup` (allowed tools, the `--mcp-config` text, `AMPI_SOCIAL_TOOLS`, the socket variables, the run's extra environment) and the whole argv a social run gets (`SOCIAL_DENIED`, `--tools ""`, `--setting-sources ""`) |
| `claude_browse_rule.json`, `claude_without_browse.json`, `claude_watcher_tools.json`, `claude_thread_id.json`, `claude_constants.json` | B3: `is_browse_rule` (171 rules, Python `\s`/`strip` semantics), `without_browse`, `watcher_tools`, `watcher_thread_id` (crc32; a lone surrogate crashes), and every constant (`COMMAND_RUNNERS`, `DENIED_TOOLS`, `SOCIAL_DENIED` ...) |
| `json_columns.json`, `json_columns.py` | R1: every JSON column, its writer line, the lines that search it as text, the dumps kwargs; `test_json_columns.py` checks the lines still say that |
| `schemas/<db>.json`, `schemas.py` | R10: pinned structure of bridge, approvals, watch, telegram, permissions, vault, flows; `describe_db(path)` is the helper |
| `test_schemas.py` | fresh databases equal the pins; upgrade paths (ALTER TABLE) from the oldest shapes equal the pins |
| `test_timestamps.py` | bridge timestamps are ISO text `YYYY-MM-DDTHH:MM:SS+00:00`; daemon timestamps are REAL epoch seconds |
| `make_sample_dbs.py DIR` | writes bridge, approvals, watch (keeper) and permissions databases with rows, only through today's Python APIs, plus `DIR/manifest.json` |
| `read_back.py DIR` | opens those databases with today's code and checks every manifest item, the raw text of JSON columns, and the volatile values |
| `test_sample_dbs.py` | make, then read back, in a temporary folder; and that `read_back` notices a changed value, JSON text or timestamp format |
| `gen_config_vectors.py` | stage 2c: records `config.py`'s `load_config` over about 460 cases (values, `ConfigError` texts, crashes) into `config_cases.json`, and the store and watcher DDL into `store_ddl.json`. Run it alone: `python tests/vectors/gen_config_vectors.py` (Linux, 3.12.3) |
| `test_config_vectors.py` | both files equal what the generator makes today; the Rust loader runs every case in `rust/crates/ampi-bridge/tests/config_cases.rs` |
| `test_store_rust.py` | the Rust store against the Python one on the same files, through `cargo run --example store_tool`: Rust reads Python's sample, Python's `read_back` passes on Rust's replay, structure and `sqlite_master` text equal, old shapes get the same ALTERs, AUTOINCREMENT ids continue across Python, Rust, Python. Skipped without cargo |

Case format: `{"python": "3.12.3", "generator": ..., "function": ..., "source": ..., "cases": [{"input": ..., "output": ...}]}`.
Bytes are base64. Text is written with `\u` escapes (ASCII file), so astral characters are surrogate pairs in the file:
a JSON reader gives back the real character.

## Out of the vectors, on purpose

- Run ids contain a clock and six random hex digits: pinned by regex and by a fixed clock only.
- `text_hashes.json` has no lone-surrogate string: `ops_telegram.text_hash` and `_hash` raise on it in Python.
- Approval nonces, run ids and session UUIDs are random: the sample databases keep them under `volatile` (equality only).
- Vault, flows and telegram databases get structure pins only (they stay Python until stage 7).

## Database facts (also in each pin under `documented_facts` and `connection`)

- No WAL; `journal_mode` is `delete`; `user_version` 0; no foreign keys; `PRAGMA foreign_keys` off.
- Python's sqlite3 module sets a 5000 ms busy timeout; flows and vault open with `isolation_level=None` (autocommit); the others use implicit transactions.
- flows sets `PRAGMA synchronous=FULL` on its connection (a connection setting, not a file property); the others run on SQLite's default, also FULL.
- Upgrades: Store, Approvals, Keeper and TelegramStore add columns with `ALTER TABLE ... ADD COLUMN` on open. Every CREATE holds the oldest
  shape, so a fresh database and an upgraded one have the same columns in the same order (added columns at the end, in the ALTER list's order).
  A port must accept both and keep appending in that order. Approvals expire `pending` rows that have no nonce on open.
