"""Stage 3: the tables the Rust front reads (op_facts.json) and the generic rules it must keep in step with."""
import hashlib
import inspect
import json
from pathlib import Path

from ampi_tools import hub_data, keeper, permissions, server
from ampi_tools.executor import Executor
from ampi_tools.ops import Policy, Services

VECTORS = Path(__file__).with_name("vectors")

# The generic rules of the Python front (R1-R5 of docs/rust/stage3-tools-front.md and what they read).
RULE_FUNCTIONS = {
    "Daemon.handle": server.Daemon.handle,
    "Daemon.run": server.Daemon.run,
    "Daemon._run_job": server.Daemon._run_job,
    "Daemon._check_caps": server.Daemon._check_caps,
    "Daemon._check_waiting": server.Daemon._check_waiting,
    "Daemon.decide": server.Daemon.decide,
    "Daemon._decide_device": server.Daemon._decide_device,
    "Daemon._decide_settings": server.Daemon._decide_settings,
    "Daemon._decide_activate": server.Daemon._decide_activate,
    "Daemon.ask_device": server.Daemon.ask_device,
    "Daemon.ask_settings": server.Daemon.ask_settings,
    "Daemon._ask_phone": server.Daemon._ask_phone,
    "Daemon._await_phone": server.Daemon._await_phone,
    "Daemon.watch_cmd": server.Daemon.watch_cmd,
    "Daemon.watch_propose": server.Daemon.watch_propose,
    "Daemon.web_cmd": server.Daemon.web_cmd,
    "Daemon.hub_cmd": server.Daemon.hub_cmd,
    "Daemon.hub_decide": server.Daemon.hub_decide,
    "Daemon._hub_decide_task": server.Daemon._hub_decide_task,
    "Daemon._hub_decided": server.Daemon._hub_decided,
    "Daemon._hub_ended": server.Daemon._hub_ended,
    "Daemon.owner_edits_ask": server.Daemon.owner_edits_ask,
    "Daemon._phone_confirms": server.Daemon._phone_confirms,
    "Daemon.topic_cmd": server.Daemon.topic_cmd,
    "Daemon._uses_of": server.Daemon._uses_of,
    "Daemon._kept_tokens": server.Daemon._kept_tokens,
    "Daemon._where": server.Daemon._where,
    "Daemon.status_of": server.Daemon.status_of,
    "Daemon.list_text": server.Daemon.list_text,
    "Daemon._while_there": server.Daemon._while_there,
    "Daemon.connection": server.Daemon.connection,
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
    "Permissions.mode": permissions.Permissions.mode,
    "Permissions._mode": permissions.Permissions._mode,
    "Permissions._own_mode": permissions.Permissions._own_mode,
    "Permissions.refuse": permissions.Permissions.refuse,
    "Permissions.refuse_lost": permissions.Permissions.refuse_lost,
    "Permissions.restricted": permissions.Permissions.restricted,
    "hub_data.phone_now": hub_data.phone_now,
    "hub_data.phone_set": hub_data.phone_set,
    "hub_data.base_value": hub_data.base_value,
    "hub_data.hub_modes": hub_data.hub_modes,
    "hub_data.set_": hub_data.set_,
    "hub_data.loosen": hub_data.loosen,
    "hub_data.told": hub_data.told,
    "hub_data.on_pages": hub_data.on_pages,
    "hub_data.pending_raw": hub_data.pending_raw,
    "hub_data.request_row": hub_data.request_row,
    "hub_data.buttons": hub_data.buttons,
    "hub_data.request": hub_data.request,
    "hub_data.info_gate": hub_data.info_gate,
    "hub_data.answer": hub_data.answer,
    "hub_data.stop": hub_data.stop,
    "hub_data.resume": hub_data.resume,
    "hub_data.pause": hub_data.pause,
    "Executor.finalize": Executor.finalize,
    "Executor._rejudge": Executor._rejudge,
    "keeper.route_fits": keeper.route_fits,
    "keeper.actual_route": keeper.actual_route,
    "keeper.parse_origin": keeper.parse_origin,
}
# Fill in with the hash printed by test_rule_functions_are_unchanged when a rule is changed on purpose, after the
# Rust front has been changed the same way.
RULES_HASH = "1a16dbdaec059db07232c357f5c5cf0a1c6b690fec302f50544f90ed5afc45d6"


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
