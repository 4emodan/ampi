"""make_sample_dbs.py then read_back.py in a temporary folder, plus checks that read_back catches changes."""

from __future__ import annotations

import json
import sqlite3

import make_sample_dbs
import pytest
import read_back
import schemas


@pytest.fixture
def sample(tmp_path):
    folder = tmp_path / "sample"
    manifest = make_sample_dbs.write(folder)
    return folder, manifest


def test_make_then_read_back(sample):
    folder, manifest = sample
    assert read_back.check(folder) == []
    assert sorted(manifest["files"]) == sorted(p.name for p in folder.glob("*.sqlite3"))
    assert manifest["checks"] and manifest["json_raw"] and manifest["volatile"]


def test_sample_structure_equals_fresh_pins(sample):
    folder, _ = sample
    for name in make_sample_dbs.paths(folder):
        pinned = json.loads((schemas.SCHEMA_DIR / f"{name}.json").read_text(encoding="utf-8"))["structure"]
        assert json.loads(json.dumps(schemas.compared(schemas.describe_db(folder / f"{name}.sqlite3")))) == pinned


def test_json_text_in_manifest_is_raw(sample):
    _, manifest = sample
    ops = [x for x in manifest["json_raw"] if x["table"] == "approvals" and x["column"] == "ops"]
    assert ops[1]["value"] == '[{"op": "telegram.send", "args": {"chat": 123, "text": "caf\\u00e9 \\u2028 \\"q\\""}}]'
    detail = [x for x in manifest["json_raw"] if x["column"] == "detail"][0]["value"]
    assert "Grüße \U0001F600" in detail            # ensure_ascii=False columns keep the characters
    items = [x for x in manifest["json_raw"] if x["column"] == "item"]
    assert any("\U0001F600" in x["value"] for x in items)


def test_every_json_column_is_covered(sample):
    _, manifest = sample
    covered = {(x["db"], x["table"], x["column"]) for x in manifest["json_raw"]}
    assert covered == {(d, t, c) for d, t, c, _ in make_sample_dbs.JSON_COLUMNS}, "a JSON column of the sample has no row"


def test_read_back_catches_changed_json_text(sample):
    folder, _ = sample
    db = sqlite3.connect(folder / "approvals.sqlite3")
    raw = db.execute("SELECT ops FROM approvals WHERE id=2").fetchone()[0]
    db.execute("UPDATE approvals SET ops=? WHERE id=2", (raw.replace(": ", ":"),))   # same value, different text
    db.commit()
    db.close()
    problems = read_back.check(folder)
    assert any("JSON text differs" in p for p in problems), problems
    assert any("read back differs" not in p for p in problems)


def test_read_back_catches_changed_value(sample):
    folder, _ = sample
    db = sqlite3.connect(folder / "bridge.sqlite3")
    db.execute("UPDATE conversations SET title='other' WHERE chat_id=1 AND thread_id=0")
    db.commit()
    db.close()
    assert any("bridge.conversation.1/0" in p for p in read_back.check(folder))


def test_read_back_catches_changed_timestamp_format(sample):
    folder, _ = sample
    db = sqlite3.connect(folder / "bridge.sqlite3")
    db.execute("UPDATE conversations SET created_at='2026-12-07 10:00:00' WHERE chat_id=1 AND thread_id=0")
    db.commit()
    db.close()
    problems = read_back.check(folder)
    assert any("volatile value changed" in p for p in problems) and any("not an ISO timestamp" in p for p in problems)


def test_refuses_a_used_folder(sample):
    folder, _ = sample
    with pytest.raises(SystemExit):
        make_sample_dbs.write(folder)
