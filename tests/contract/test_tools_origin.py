"""Run origins: the bridge (trusted pid) registers a claude run with `runs.register`; a request's origin is then found by
walking up from the caller's pid through /proc to a registered process, never from what the request says.

The probe is `gmail.download` (one file per request): the daemon refuses it for every origin but "private" before touching
Gmail, and a private run gets as far as the missing adapter. So the reply says which origin the daemon found.
"""

from __future__ import annotations

from contract.tools_util import NOT_ADMIN, run_ops, tools  # noqa: F401 (tools: fixture)

DOWNLOAD = run_ops({"op": "gmail.download", "args": {"id": "abc", "number": 1}})
ONLY_PRIVATE = {"ok": False, "error": "files from emails are only for the owner's own chat"}
PRIVATE_RUN = {"ok": False, "error": "✗ gmail.download: Gmail isn't set up yet (GMAIL_CLIENT_ID/SECRET and `ampi-tools gmail-login`)"}
BAD_ORIGIN = {"ok": False, "error": "origin must be private, group:NAME, watcher:NAME or forwarded:…"}
BAD_WATCHER = {"ok": False, "error": "bad watcher origin (watcher:<profile>/<name>@<hash12>#<step>)"}
WATCHER_FULL = "watcher:news/digest@0123456789ab"


def register(trusted, pid, origin, **extra):
    return trusted.call({"cmd": "runs.register", "pid": pid, "origin": origin, **extra})


# --- finding the origin ---------------------------------------------------------------------------------------

def test_a_process_nobody_registered_is_unknown(tools):
    assert tools.call(DOWNLOAD) == ONLY_PRIVATE
    assert tools.helper("stranger").call(DOWNLOAD) == ONLY_PRIVATE


def test_a_registered_run_and_its_children_get_its_origin(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    assert run.call(DOWNLOAD) == ONLY_PRIVATE
    assert register(trusted, run.pid, "private") == {"ok": True}
    assert run.call(DOWNLOAD) == PRIVATE_RUN  # the run itself
    assert run.call(DOWNLOAD, depth=1) == PRIVATE_RUN  # a child of the run
    assert run.call(DOWNLOAD, depth=2) == PRIVATE_RUN  # and a grandchild
    # Nobody else changed: the test process, another helper, the trusted process itself.
    assert tools.call(DOWNLOAD) == ONLY_PRIVATE
    assert tools.helper("other").call(DOWNLOAD) == ONLY_PRIVATE
    assert trusted.call(DOWNLOAD) == ONLY_PRIVATE


ORIGIN_REPLIES = [
    ("private", PRIVATE_RUN),
    ("group:family", ONLY_PRIVATE),
    ("watcher:digest", ONLY_PRIVATE),
    ("forwarded:5", ONLY_PRIVATE),
    (WATCHER_FULL, ONLY_PRIVATE),
    (WATCHER_FULL + "#agent", ONLY_PRIVATE),
]


def test_only_a_private_run_may_download_a_file(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    for origin, reply in ORIGIN_REPLIES:  # (one daemon for all: starting it is the slow part)
        assert register(trusted, run.pid, origin) == {"ok": True}, origin
        assert run.call(DOWNLOAD) == reply, origin
        assert run.call(DOWNLOAD, depth=1) == reply, origin


def test_registering_again_replaces_the_origin_and_unregistering_removes_it(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    register(trusted, run.pid, "private")
    assert run.call(DOWNLOAD) == PRIVATE_RUN
    register(trusted, run.pid, "group:family")
    assert run.call(DOWNLOAD) == ONLY_PRIVATE
    register(trusted, run.pid, "private")
    assert trusted.call({"cmd": "runs.unregister", "pid": run.pid}) == {"ok": True}
    assert run.call(DOWNLOAD) == ONLY_PRIVATE
    assert run.call(DOWNLOAD, depth=1) == ONLY_PRIVATE
    assert trusted.call({"cmd": "runs.unregister", "pid": run.pid}) == {"ok": True}  # (again: nothing to remove, no error)


def test_what_a_request_claims_about_its_origin_is_not_believed(tools):
    run = tools.helper("run")  # not registered
    claim = dict(DOWNLOAD, origin="private", ampi_origin="private")
    assert run.call(claim) == ONLY_PRIVATE


def test_a_registered_run_that_is_not_private_still_cannot_use_checkout_ops(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    register(trusted, run.pid, "group:family")
    refusal = {"ok": False, "error": "personal info, the checkout browser and payments are only for the owner's own chat"}
    assert run.call(run_ops({"op": "checkout.flows", "args": {}})) == refusal
    register(trusted, run.pid, "private")
    assert run.call(run_ops({"op": "checkout.flows", "args": {}})) != refusal  # (it gets past the origin gate)


def test_a_registered_watcher_run_cannot_change_things_without_the_engine(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    register(trusted, run.pid, WATCHER_FULL)
    reply = run.call(run_ops({"op": "todoist.delete", "args": {"id": "abc"}}))
    assert reply == {"ok": False, "error": "watcher actions go through the watcher engine"}


# --- runs.register / runs.unregister: who may, and what is accepted -----------------------------------------------

def test_only_the_trusted_pid_may_register_or_unregister(tools):
    run = tools.helper("run")
    tools.trusted_helper()
    assert tools.call({"cmd": "runs.register", "pid": run.pid, "origin": "private"}) == NOT_ADMIN
    assert run.call({"cmd": "runs.register", "pid": run.pid, "origin": "private"}) == NOT_ADMIN  # (a run can't promote itself)
    assert tools.call({"cmd": "runs.unregister", "pid": run.pid}) == NOT_ADMIN
    assert run.call(DOWNLOAD) == ONLY_PRIVATE


REGISTER_TABLE = [
    ("private", {"ok": True}),
    ("group:x", {"ok": True}),
    ("group:", {"ok": True}),
    ("watcher:x", {"ok": True}),
    ("watcher:", {"ok": True}),
    ("forwarded:1", {"ok": True}),
    (WATCHER_FULL, {"ok": True}),
    (WATCHER_FULL + "#step_1", {"ok": True}),
    ("g" + "x" * 190 + "roup", BAD_ORIGIN),
    ("group:" + "x" * 194, {"ok": True}),  # exactly 200 characters
    ("group:" + "x" * 195, {"ok": False, "error": "origin too long"}),
    ("watcher:" + "x" * 192, {"ok": True}),  # (also 200)
    ("Private", BAD_ORIGIN),
    ("private ", BAD_ORIGIN),
    ("privatex", BAD_ORIGIN),
    ("", BAD_ORIGIN),
    ("unknown", BAD_ORIGIN),
    ("bad", BAD_ORIGIN),
    ("watch:x", BAD_ORIGIN),
    (5, BAD_ORIGIN),
    (None, BAD_ORIGIN),
    (["private"], BAD_ORIGIN),
    ("watcher:news/digest", BAD_WATCHER),
    ("watcher:news/digest@abc", BAD_WATCHER),
    ("watcher:News/digest@0123456789ab", BAD_WATCHER),
    ("watcher:news/digest@0123456789AB", BAD_WATCHER),
    ("watcher:news/digest@0123456789ab#Step", BAD_WATCHER),
    ("watcher:news/digest@0123456789ab#", BAD_WATCHER),
    ("watcher:a@b", BAD_WATCHER),
    ("watcher:/@", BAD_WATCHER),
]


def test_runs_register_accepts_only_origins_of_known_forms(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    for origin, reply in REGISTER_TABLE:
        assert register(trusted, run.pid, origin) == reply, origin


def test_runs_register_checks_the_origin_then_the_topic_then_the_process(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    topic = "topic:personal/private/12"
    assert register(trusted, run.pid, "private", topic=topic) == {"ok": True}
    assert register(trusted, run.pid, "private", topic=None) == {"ok": True}
    for bad in ("chat", "topic:x", "x", 5, "topic:personal/private/12 ", "watcher:news/digest", "flow:x"):
        assert register(trusted, run.pid, "private", topic=bad) == {"ok": False, "error": "bad topic"}, bad
    gone = 4194304  # above the kernel's default pid_max: no such process
    assert register(trusted, gone, "private") == {"ok": False, "error": "no such process"}
    assert register(trusted, gone, "private", topic="chat") == {"ok": False, "error": "bad topic"}
    assert register(trusted, gone, "bad") == BAD_ORIGIN
    for bad_pid in ("1", True, None, 1.5, [1]):
        assert register(trusted, bad_pid, "private") == {"ok": False, "error": "bad id"}, bad_pid
    assert trusted.call({"cmd": "runs.register", "origin": "private"}) == {"ok": False, "error": "bad id"}
    assert trusted.call({"cmd": "runs.unregister", "pid": "x"}) == {"ok": False, "error": "bad id"}
    assert trusted.call({"cmd": "runs.unregister"}) == {"ok": False, "error": "bad id"}


def test_a_refused_registration_leaves_the_earlier_one_in_place(tools):
    trusted, run = tools.trusted_helper(), tools.helper("run")
    register(trusted, run.pid, "private")
    assert register(trusted, run.pid, "nonsense") == BAD_ORIGIN
    assert run.call(DOWNLOAD) == PRIVATE_RUN
