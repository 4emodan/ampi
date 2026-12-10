"""Stage 3: the tables the Rust front reads (op_facts.json) and the generic rules it must keep in step with."""
import hashlib
import inspect
import json
from pathlib import Path

from ampi_tools import keeper, server
from ampi_tools.executor import Executor
from ampi_tools.ops import Policy, Services

VECTORS = Path(__file__).with_name("vectors")

# The generic rules of the Python front (R1-R5 of docs/rust/stage3-tools-front.md and what they read).
RULE_FUNCTIONS = {
    "Daemon.run": server.Daemon.run,
    "Daemon._run_job": server.Daemon._run_job,
    "Daemon._check_caps": server.Daemon._check_caps,
    "Daemon._check_waiting": server.Daemon._check_waiting,
    "Daemon.decide": server.Daemon.decide,
    "Daemon._decide_watch_action": server.Daemon._decide_watch_action,
    "Daemon.watcher_action": server.Daemon.watcher_action,
    "Daemon._watcher_action": server.Daemon._watcher_action,
    "Daemon._check_watcher_caps": server.Daemon._check_watcher_caps,
    "Daemon._checkout_gate": server.Daemon._checkout_gate,
    "Daemon._pending_pay_at": server.Daemon._pending_pay_at,
    "Daemon._expire_checkout_at": server.Daemon._expire_checkout_at,
    "Daemon._scope": server.Daemon._scope,
    "Daemon._may_see": server.Daemon._may_see,
    "Daemon.still_allowed": server.Daemon.still_allowed,
    "Facts.critical": server.Facts.critical,
    "keeper.route_fits": keeper.route_fits,
    "keeper.actual_route": keeper.actual_route,
    "keeper.parse_origin": keeper.parse_origin,
}
# Fill in with the hash printed by test_rule_functions_are_unchanged when a rule is changed on purpose, after the
# Rust front has been changed the same way.
RULES_HASH = "425d2f13d8617da94df261a7128b6db54665ce8133bbcb1d2906fe164a2997a1"


def rules_hash() -> str:
    h = hashlib.sha256()
    for name, fn in RULE_FUNCTIONS.items():
        h.update(name.encode() + b"\0" + inspect.getsource(fn).encode() + b"\0")
    return h.hexdigest()


def test_op_facts_match_the_snapshot():
    """What the executor tells the front in its first message about every op (critical, labels, notes, levels,
    the op groups); the Rust front is built from this file."""
    now = json.loads(json.dumps(Executor(Services(), Policy()).op_facts()))
    assert now == json.loads((VECTORS / "op_facts.json").read_text(encoding="utf-8")), \
        "op_facts changed: update tests/vectors/op_facts.json and the Rust front's tables together"


def test_rule_functions_are_unchanged():
    assert rules_hash() == RULES_HASH, (
        "a generic rule function of the tools front changed: the Rust front (R1-R5, docs/rust/stage3-tools-front.md) "
        f"must change the same way; then set RULES_HASH to {rules_hash()}")
