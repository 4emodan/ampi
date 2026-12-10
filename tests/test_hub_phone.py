"""The hub's Phone page (hub_data.phone, phone_set): each app's mode on Ampi's phone; stricter at once, looser asks."""

from __future__ import annotations

import pytest
from test_device import BRIDGE, SETTINGS, WOLT, ask, items, phone, run  # noqa: F401 (fixture)

from ampi_tools import hub_data
from ampi_tools.todoist import ToolError
from sync_call import run

RULES = {"apps": {WOLT: "ask", SETTINGS: "ask"}}


def approve(d, item):
    run(d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE))
    return run(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"], "message_id": 9}, BRIDGE))


def test_the_page_lists_config_apps_and_those_the_phone_has(phone):
    d, p = phone(rules=RULES)
    page = run(hub_data.answer(d, "hub.phone", {}))
    assert page["configured"] and page["default"] == "ask" and not page["known"]
    assert [a["app"] for a in page["apps"]] == [SETTINGS, WOLT] and page["apps"][1]["from"] == "box"
    ask(d, "device.apps")  # `device apps` fills the list
    page = run(hub_data.answer(d, "hub.phone", {}))
    assert page["known"] and {a["app"]: a["label"] for a in page["apps"]}[WOLT] == "Wolt"


def test_stricter_applies_at_once_and_reaches_the_phones_rules(phone):
    d, p = phone(rules=RULES)
    out = run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "off"]}}))
    assert out == {"ok": True, "changed": 1, "approval": None}
    assert "off" in ask(d, "device.open", app=WOLT)["error"]
    with pytest.raises(ToolError, match="meanwhile"):
        run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "read"]}}))


def test_looser_asks_in_telegram_and_applies_only_when_approved(phone):
    d, p = phone(rules=RULES)
    d.owner_edits_ask = lambda: True  # as while approvals need the owner's fingerprint
    out = run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "full"], "*": ["ask", "read"]}}))
    assert out["approval"] and out["changed"] == 1  # "*": ask -> read is stricter
    assert run(hub_data.answer(d, "hub.phone", {}))["waiting"] == {WOLT: "full"}
    assert ask(d, "device.open", app=WOLT)["approval"]  # still asks
    (item,) = [i for i in items(d) if "Let Ampi do more" in i["summary"]]
    assert approve(d, item)["status"] == "done"
    assert ask(d, "device.tap", app=WOLT, x=540, y=2050)["ok"] and "approval" not in ask(d, "device.tap", app=WOLT, x=540, y=2050)
    assert "read" in ask(d, "device.open", app="org.example.other")["error"]  # the new default


def test_a_second_request_replaces_the_first(phone):
    d, p = phone(rules=RULES)
    d.owner_edits_ask = lambda: True  # as while approvals need the owner's fingerprint
    run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "full"]}}))
    run(hub_data.answer(d, "hub.phoneset", {"changes": {"com.news": ["ask", "full"]}}))
    pending = [i for i in items(d) if "Let Ampi do more" in i["summary"]]
    assert len(pending) == 1 and WOLT in pending[0]["summary"] and "com.news" in pending[0]["summary"]


def test_bad_changes_are_refused(phone):
    d, p = phone(rules=RULES)
    for changes in ({}, {WOLT: ["ask", "maybe"]}, {"not a package": ["ask", "off"]}, {WOLT: ["ask", "ask"]},
                    {"com.termux": ["ask", "full"]}):
        with pytest.raises(ToolError):
            run(hub_data.answer(d, "hub.phoneset", {"changes": changes}))


def test_the_hub_modes_survive_a_restart(phone, tmp_path):
    from ampi_tools import ops_device as dev
    from ampi_tools.permissions import Permissions
    db = Permissions(tmp_path / "p.sqlite3")
    db.set_device_modes({WOLT: ["ask", "full"]}, "hub", {WOLT: "ask"})
    side = dev.DeviceSide(None, dev.DeviceRules.parse(RULES))
    dev.apply_modes(side, db.device_modes())
    assert side.rules.mode(WOLT) == "full" and side.base.mode(WOLT) == "ask"
    # Root changes config.toml for that app: the hub's setting no longer counts (root's file has the last word).
    side = dev.DeviceSide(None, dev.DeviceRules.parse({"apps": {WOLT: "off"}}))
    dev.apply_modes(side, db.device_modes())
    assert side.rules.mode(WOLT) == "off"


def test_an_approval_waiting_for_an_app_made_stricter_does_nothing(phone):
    d, p = phone(rules=RULES)
    assert ask(d, "device.clear", app=WOLT)["approval"]
    (item,) = items(d)
    run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "off"]}}))
    out = approve(d, item)
    assert out["status"] == "failed" and "off" in out["text"] and not [c for c in p.calls if c["cmd"] == "clear"]


def test_a_stricter_save_leaves_its_app_out_of_a_waiting_request(phone):
    d, p = phone(rules=RULES)
    d.owner_edits_ask = lambda: True  # as while approvals need the owner's fingerprint
    run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "full"], "com.news": ["ask", "full"]}}))
    run(hub_data.answer(d, "hub.phoneset", {"changes": {WOLT: ["ask", "read"], "com.other": ["ask", "full"]}}))
    (item,) = [i for i in items(d) if "Let Ampi do more" in i["summary"]]
    assert WOLT not in item["summary"] and "com.news" in item["summary"] and "replaces request" in item["summary"]
    assert approve(d, item)["status"] == "done"
