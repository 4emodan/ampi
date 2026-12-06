"""Today's code reproduces every vector file on whatever Python runs the tests (no version skips: R13).

A failure here means either the code changed a derived value (a Rust port would now disagree with the Python
it replaces) or this Python formats something differently from 3.12.3, the server's. Either way, look at it.
"""

from __future__ import annotations

import json

import pytest
import vectorlib

VECTORS = {v.name: v for v in vectorlib.VECTORS}


def load(name: str) -> dict:
    return json.loads((vectorlib.HERE / f"{name}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_vector_file_header(name):
    doc = load(name)
    assert doc["python"] == "3.12.3"
    assert doc["generator"] == "tests/vectors/gen_vectors.py"
    assert doc["function"] == VECTORS[name].function
    assert doc["source"] == VECTORS[name].source
    assert doc["cases"], "no cases"
    for case in doc["cases"]:
        assert set(case) == {"input", "output"}


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_vector_cases_reproduce(name):
    v = VECTORS[name]
    doc = load(name)
    bad = []
    for i, case in enumerate(doc["cases"]):
        got = vectorlib.jsonable(v.run(case["input"]))
        if got != case["output"]:
            bad.append((i, str(case["input"])[:200], case["output"], got))
    assert not bad, f"{len(bad)} of {len(doc['cases'])} cases differ; first: {bad[0]}"


def test_inputs_are_what_the_generator_would_use():
    """The files hold today's inputs: adding a case to vectorlib without regenerating is caught."""
    for name, v in VECTORS.items():
        stored = [c["input"] for c in load(name)["cases"]]
        assert stored == [vectorlib.jsonable(i) for i in v.inputs], f"{name}.json is stale: regenerate on 3.12.3"


def test_run_id_regex_in_file_matches_code():
    assert load("idem_keys")["run_id_regex"] == vectorlib.RUN_ID_REGEX
