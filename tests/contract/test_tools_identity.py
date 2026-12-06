"""Who is asking: the trusted unit's MainPID (ADMIN commands), the daemon's own uid (hub.*), the dashboard's uid (web.*).

The fake systemctl maps the trusted unit to a helper process that connects from its own pid, never to pytest's.
"""

from __future__ import annotations

import shutil
import subprocess
import sys

import pytest
from contract.tools_util import NOT_ADMIN, UNIT, start_daemon, tools  # noqa: F401 (tools: fixture)

# Every command the daemon only answers to the bridge's main process (ADMIN in server.py), as of today.
ADMIN = ["approvals.pending", "approvals.notified", "approvals.decide", "notices.ack", "runs.register", "home.timezone",
         "info.overview", "info.revoke_grant", "runs.unregister", "telegram.protect", "device.quiet",
         "watch.propose", "watch.get", "watch.list", "watch.status", "watch.delete", "watch.space_get", "watch.space_put",
         "watch.audit", "watch.run", "watch.settings", "web.link", "web.out", "topic.get", "topic.set", "topic.deliver"]

HUB_HOME_KEYS = {"ok", "pending", "stopped", "changes", "watchers", "today", "recent", "limits"}


# --- ADMIN commands ---------------------------------------------------------------------------------------------

def test_an_admin_command_from_the_mapped_process_works(tools):
    trusted = tools.trusted_helper()
    assert trusted.call({"cmd": "approvals.pending"}) == {"ok": True, "items": [], "notices": []}
    assert trusted.call({"cmd": "device.quiet"}) == {"ok": True, "since": None, "last": None, "configured": False}


def test_an_admin_command_from_another_pid_is_refused(tools):
    tools.trusted_helper()  # (a trusted process exists; it is just not the caller)
    for cmd in ADMIN:  # (one daemon for all of them: starting it is the slow part)
        assert tools.call({"cmd": cmd}) == NOT_ADMIN, cmd
        assert tools.call({"cmd": cmd, "id": 1, "pid": 1, "origin": "private", "ops": []}) == NOT_ADMIN, cmd


def test_the_refusal_is_the_same_for_every_untrusted_helper(tools):
    tools.trusted_helper()
    other = tools.helper("other")
    assert other.call({"cmd": "approvals.pending"}) == NOT_ADMIN


def test_nothing_is_trusted_while_the_unit_has_no_main_pid(tools):
    helper = tools.helper()  # (the map still says 0 for every unit, as systemd does for a stopped one)
    assert helper.call({"cmd": "approvals.pending"}) == NOT_ADMIN
    tools.ct.set_systemctl({UNIT: 0})
    assert helper.call({"cmd": "approvals.pending"}) == NOT_ADMIN


def test_a_child_of_the_trusted_process_is_not_trusted(tools):
    trusted = tools.trusted_helper()
    assert trusted.call({"cmd": "approvals.pending"}, depth=0)["ok"] is True
    assert trusted.call({"cmd": "approvals.pending"}, depth=1) == NOT_ADMIN


def test_the_mapping_is_read_afresh_when_it_changes(tools):
    first, second = tools.helper("first"), tools.helper("second")
    tools.ct.set_systemctl({UNIT: first.pid})
    assert first.call({"cmd": "approvals.pending"})["ok"] is True
    assert second.call({"cmd": "approvals.pending"}) == NOT_ADMIN
    tools.ct.set_systemctl({UNIT: second.pid})
    assert first.call({"cmd": "approvals.pending"}) == NOT_ADMIN
    assert second.call({"cmd": "approvals.pending"})["ok"] is True


def test_another_unit_in_the_map_does_not_count(tools):
    helper = tools.helper()
    tools.ct.set_systemctl({"claude-assistant.service": helper.pid, "other.service": helper.pid})
    assert helper.call({"cmd": "approvals.pending"}) == NOT_ADMIN


def test_the_default_trusted_unit_is_claude_assistant_service(ct, targets):
    d = start_daemon(ct, targets, unit=None)  # no trusted_unit in config.toml
    helper = d.helper()
    ct.set_systemctl({UNIT: helper.pid})
    assert helper.call({"cmd": "approvals.pending"}) == NOT_ADMIN
    ct.set_systemctl({"claude-assistant.service": helper.pid})
    assert helper.call({"cmd": "approvals.pending"})["ok"] is True


def test_commands_that_are_not_admin_are_answered_to_anyone(tools):
    assert tools.call({"cmd": "approvals.list"}) == {"ok": True, "text": "No approval requests yet."}
    assert tools.call({"cmd": "social.sessions"}) == {"ok": True, "instagram": False, "threads": False}
    assert tools.call({"cmd": "approvals.status", "id": 1}) == {"ok": False, "error": "no such request"}


def test_watcher_only_ops_are_refused_to_anyone_but_the_bridge(tools):
    refusal = {"ok": False, "error": "youtube.ids/youtube.show are for watchers; use `youtube feed` / `youtube video`"}
    request = {"cmd": "run", "ops": [{"op": "gmail.meta", "args": {}}]}
    assert tools.call(request) == refusal
    assert tools.trusted_helper().call(request) != refusal  # (it gets past this gate; what it does next is another case)


# --- hub.* from the daemon's own uid ------------------------------------------------------------------------------

def test_hub_commands_work_from_the_daemons_own_uid(tools):
    home = tools.call({"cmd": "hub.home"})
    assert set(home) == HUB_HOME_KEYS and home["ok"] is True
    assert home["pending"] == [] and home["stopped"] is False and home["changes"] == "default"
    assert home["limits"] == {"chat": 0, "topics": 0}
    overview = tools.call({"cmd": "hub.overview"})
    assert overview["ok"] is True and overview["sections"][0]["title"] == "Accounts"
    assert tools.call({"cmd": "hub.topics"}) == {"ok": True, "topics": []}


def test_hub_commands_check_their_arguments(tools):
    assert tools.call({"cmd": "hub.set", "scope": "chat"}) == {"ok": False, "error": "no changes"}
    assert tools.call({"cmd": "hub.set", "scope": "nowhere", "changes": {}}) == {"ok": False, "error": "bad scope"}


def test_a_hub_command_needs_no_trusted_pid(tools):
    helper = tools.helper()  # (a helper that is not trusted: same uid, so the hub answers it)
    assert set(helper.call({"cmd": "hub.home"})) == HUB_HOME_KEYS


# --- R8: the dashboard's uid (web.*) ---------------------------------------------------------------------------
#
# A second uid is not available to an unprivileged test (no newuidmap), but a user namespace maps the test user to one
# uid, and a bind-mounted /etc/passwd can name that uid "ampidash": the daemon (run inside the namespace) then sees every
# caller as the dashboard. That covers the rule "nothing but web.* for that user"; the opposite rule ("hub.* from a
# foreign uid is refused") needs a second uid and stays a gap (see the report).

def can_unshare() -> bool:
    if sys.platform != "linux" or shutil.which("unshare") is None:
        return False
    return subprocess.run(["unshare", "-Urm", "true"], capture_output=True).returncode == 0


needs_userns = pytest.mark.skipif(not can_unshare(), reason="no unprivileged user namespaces (unshare -Urm)")

WEB_OFF = {"ok": False, "error": "signed out: send /dashboard to Ampi"}
NO_LINK = {"ok": False, "error": "this link was used or is too old: send /dashboard to Ampi again"}
NOT_FOR_DASH = {"ok": False, "error": "not for the dashboard"}


@pytest.fixture
def dash_daemon(ct, targets):
    passwd = ct.root / "passwd"
    passwd.write_text("ampidash:x:0:0::/nonexistent:/usr/sbin/nologin\n")
    wrap = ["unshare", "-Urm", "bash", "-c", f'mount --bind "{passwd}" /etc/passwd && exec "$@"', "ampi-ct"]
    return start_daemon(ct, targets, '[web]\nurl = "https://dash.test"\n', wrap=wrap)


@needs_userns
def test_the_dashboard_uid_gets_only_web_commands(dash_daemon):
    d = dash_daemon
    # Sign-in with a key nobody made: refused (the real key needs web.link, which only the bridge may ask, and in this
    # setup every caller, the bridge included, is the dashboard).
    assert d.call({"cmd": "web.login", "key": "x" * 43}) == NO_LINK
    assert d.call({"cmd": "web.login"}) == NO_LINK
    assert d.call({"cmd": "web.logout", "session": "nope"}) == WEB_OFF
    assert d.call({"cmd": "hub.home"}) == WEB_OFF  # (hub.* goes through a session here, not the uid check)
    assert d.call({"cmd": "hub.home", "session": "x" * 43}) == WEB_OFF
    for cmd in ("run", "approvals.list", "approvals.pending", "web.link", "runs.register", "no.such", None):
        assert d.call({"cmd": cmd, "ops": [{"op": "maps.link", "args": {"query": "x"}}]}) == NOT_FOR_DASH, cmd


@needs_userns
def test_the_dashboard_uid_is_not_helped_by_the_trusted_pid(dash_daemon):
    trusted = dash_daemon.trusted_helper()
    assert trusted.call({"cmd": "approvals.pending"}) == NOT_FOR_DASH
    assert trusted.call({"cmd": "web.link"}) == NOT_FOR_DASH


@pytest.mark.skipif(shutil.which("getent") is not None and subprocess.run(["getent", "passwd", "ampidash"], capture_output=True).returncode == 0,
                    reason="this machine has a user called ampidash")
def test_web_commands_from_the_daemons_uid_when_there_is_no_ampidash_user(tools):
    # (the sandbox has no user called ampidash: web.* is not special for anybody)
    assert tools.call({"cmd": "web.login", "key": "x"}) == {"ok": False, "error": "unknown command 'web.login'"}
    assert tools.call({"cmd": "web.logout", "session": "x"}) == {"ok": False, "error": "unknown command 'web.logout'"}
