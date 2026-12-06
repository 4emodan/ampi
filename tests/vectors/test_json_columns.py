"""R1: json_columns.json is current, and every writer / search line it names still says what it claims."""

from __future__ import annotations

import json
import re

import json_columns as jc
import schemas


def stored() -> dict:
    return json.loads((jc.HERE / "json_columns.json").read_text(encoding="utf-8"))


def test_file_is_current():
    doc = stored()
    assert doc["python"] == "3.12.3"
    assert doc["columns"] == json.loads(json.dumps(jc.COLUMNS))
    assert doc["not_json_like"] == jc.NOT_JSON_LIKE


def test_writers_still_call_json_dumps():
    for c in jc.COLUMNS:
        for ref in [c["writer"], *c["also_written_at"]]:
            line = jc.line_of(ref)
            assert "json.dumps" in line or "p[\"manifest\"]" in line, (c["table"], c["column"], ref, line)
            if "json.dumps" in line:
                assert ("ensure_ascii=False" in line) == (c["dumps_kwargs"] == {"ensure_ascii": False}), (ref, line)


def test_searched_lines_still_search():
    for c in jc.COLUMNS:
        for ref in c["searched_at"]:
            assert jc.LINE_PATTERNS[ref] in jc.line_of(ref), (ref, jc.line_of(ref))


def test_text_searched_set():
    assert [(c["table"], c["column"]) for c in jc.COLUMNS if c["text_searched"]] == [("approvals", "ops")]


def test_every_column_exists_in_the_pinned_schema():
    for c in jc.COLUMNS:
        tables = json.loads((schemas.SCHEMA_DIR / f"{c['db'].split('.')[0]}.json").read_text(encoding="utf-8"))["structure"]["tables"]
        assert c["column"] in [x["name"] for x in tables[c["table"]]["columns"]], c


def test_no_json_column_missing():
    """Any other json.dumps feeding an execute() in the stores would be a column this list does not know."""
    import pathlib
    root = jc.ROOT / "src"
    listed = {(f"src/{ref.split(':')[0].split('src/')[-1]}", int(ref.rsplit(':', 1)[1]))
              for c in jc.COLUMNS for ref in [c["writer"], *c["also_written_at"]]}
    found = set()
    for path in [root / "ampi_tools" / "keeper.py", root / "ampi_tools" / "ops.py", root / "ampi_tools" / "permissions.py",
                 root / "ampi_tools" / "ops_telegram.py", root / "assistant_bridge" / "store.py",
                 root / "assistant_bridge" / "watch" / "db.py", root / "ampi_tools" / "vault.py", root / "ampi_tools" / "ops_flow.py"]:
        rel = "src/" + path.relative_to(root).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines, 1):
            if "json.dumps" in line and re.search(r"\(|,", line) and rel != "src/ampi_tools/vault.py":
                # dumps inside a statement that writes to the database: look at this line and the two before it
                context = " ".join(lines[max(0, n - 4):n])
                if re.search(r"INSERT|UPDATE|execute|VALUES", context) and "wr.write" not in line:
                    found.add((rel, n))
    # lines that dump but are not stored in a column (reads, display, or the grant/proposal copies counted above)
    ignored = {("src/ampi_tools/ops.py", 1495), ("src/ampi_tools/keeper.py", 455), ("src/ampi_tools/keeper.py", 260),
               ("src/ampi_tools/ops.py", 1326)}
    missing = {x for x in found - listed - ignored}
    # json.dumps(ops) etc. on neighbouring lines of one statement are covered by the statement's first writer line
    near = {m for m in missing if any(r == m[0] and abs(n - m[1]) <= 3 for r, n in listed)}
    assert not (missing - near), f"json.dumps writes the list does not name: {sorted(missing - near)}"
