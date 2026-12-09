"""config_cases.json and store_ddl.json are what gen_config_vectors.py makes today (Python 3.12.3, Linux).

The Rust loader runs every case in rust/crates/ampi-bridge/tests/config_cases.rs; this test keeps the recorded file honest.
"""

from __future__ import annotations

import sys

import gen_config_vectors as g
import pytest
from vectorlib import HERE

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the cases record Linux paths and permissions")


def test_config_cases_are_current():
    assert (HERE / "config_cases.json").read_text(encoding="utf-8") == g.dumps(g.doc())


def test_store_ddl_is_current():
    assert (HERE / "store_ddl.json").read_text(encoding="utf-8") == g.dumps(g.ddl_doc())


def test_every_kind_of_result_is_covered():
    kinds = {next(iter(c["output"])) for c in g.doc()["cases"]}
    assert kinds == {"ok", "error", "crash"}
