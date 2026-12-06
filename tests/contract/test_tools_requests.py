"""The refused-request table on the request path (`cmd: run`): today's first error for each kind of bad request.

Sent from the test process, so the origin is "unknown" (no registered run) and nothing is trusted. No adapter has
credentials, so everything an adapter would do stops at "isn't set up". A request is refused whole when it fails the
checks before running ("gate"); one that gets past them runs its ops in order and stops at the first failure, reporting
the steps ("run"). Values were recorded from Python 3.12.3.

Out of scope here (docs/rust/stage0-contract-harness.md, R6): the keeper path, and ops that need Gmail/Todoist HTTP.
"""

from __future__ import annotations

import json

import pytest
from contract.tools_util import run_ops, tools  # noqa: F401 (tools: fixture)

TASKS = {"op": "todoist.tasks", "args": {}}
LINK = {"op": "maps.link", "args": {"query": "x"}}
LINK_URL = "https://www.google.com/maps/search/?api=1&query=x"
NO_TODOIST = "✗ todoist.tasks: Todoist isn't set up yet (TODOIST_TOKEN in /home/ampitools/env)"
OWN_CHAT = "personal info, the checkout browser and payments are only for the owner's own chat"
PHONE = "Ampi's phone is only for the owner's own chat and approved watchers"
SOCIAL = ("Instagram and Threads content can only be read in a conversation the owner switched to social mode (/social in "
          "their private chat), not from here.")
GOOGLE = ("Google isn't set up (GOOGLE_CLIENT_ID/SECRET, or the GMAIL_ ones, in /home/ampitools/env, then "
          "`ampi-tools google-login`)")


def refused(error: str) -> dict:
    return {"ok": False, "error": error}


def raw_ops(ops, **extra) -> dict:
    return {"cmd": "run", "ops": ops, **extra}


# (id, request, expected reply)
TABLE = [
    # --- the list of operations itself
    ("no-ops-key", {"cmd": "run"}, refused("no operations")),
    ("ops-empty", raw_ops([]), refused("no operations")),
    ("ops-not-a-list", raw_ops("todoist.tasks"), refused("no operations")),
    ("ops-a-dict", raw_ops({"op": "todoist.tasks"}), refused("no operations")),
    ("unknown-op", raw_ops([{"op": "no.such", "args": {}}]), refused("unknown operation 'no.such'")),
    # --- arguments
    ("args-missing-is-fine", raw_ops([{"op": "todoist.tasks"}]), refused(NO_TODOIST)),
    ("args-null-is-fine", raw_ops([{"op": "todoist.tasks", "args": None}]), refused(NO_TODOIST)),
    ("null-values-are-dropped", raw_ops([{"op": "todoist.tasks", "args": {"limit": None}}]), refused(NO_TODOIST)),
    ("args-not-an-object", raw_ops([{"op": "todoist.tasks", "args": "x"}]), refused("todoist.tasks: args must be an object")),
    ("unknown-argument", raw_ops([{"op": "todoist.tasks", "args": {"bogus": 1}}]),
     refused("todoist.tasks: unknown argument 'bogus'")),
    ("path-only-for-attach", raw_ops([{"op": "todoist.tasks", "args": {"path": "/etc/passwd"}}]),
     refused("todoist.tasks: unknown argument 'path'")),
    ("data-only-for-attach", raw_ops([{"op": "gmail.search", "args": {"data": "AAAA"}}]),
     refused("gmail.search: unknown argument 'data'")),
    ("wrong-type", raw_ops([{"op": "todoist.tasks", "args": {"limit": "x"}}]), refused("todoist.tasks limit: expected a number")),
    ("bool-is-not-a-number", raw_ops([{"op": "todoist.tasks", "args": {"limit": True}}]),
     refused("todoist.tasks limit: expected a number")),
    ("text-too-long", raw_ops([{"op": "todoist.tasks", "args": {"filter": "x" * 400}}]),
     refused("todoist.tasks filter: text too long or not text (max 300 characters)")),
    ("line-break-in-oneline-field", raw_ops([{"op": "todoist.tasks", "args": {"filter": "a\nb"}}]),
     refused("todoist.tasks filter: this field can't contain line breaks")),
    ("bad-id", raw_ops([{"op": "gmail.read", "args": {"id": "no spaces!"}}]), refused("gmail.read id: bad id 'no spaces!'")),
    ("number-out-of-range", raw_ops([{"op": "gmail.download", "args": {"id": "abc", "number": 0}}]),
     refused("gmail.download number: the number of a file, as `gmail files` shows it")),
    # --- the size of the batch
    ("101-ops", raw_ops([TASKS] * 101), refused("at most 100 operations per request")),
    ("100-ops-run-until-the-first-failure", raw_ops([TASKS] * 100),
     refused(NO_TODOIST + "\n(step 1 of 100 failed; 0 done before it, 99 not run)")),
    ("4-youtube-searches", raw_ops([{"op": "youtube.search", "args": {"query": "a"}}] * 4),
     refused("at most 3 YouTube searches per request (they use a lot of the daily quota)")),
    # --- mixed batches: validation sees every op before anything runs, and the first error wins
    ("unknown-op-after-a-good-one", raw_ops([TASKS, {"op": "no.such"}]), refused("unknown operation 'no.such'")),
    ("unknown-op-before-a-good-one", raw_ops([{"op": "no.such"}, TASKS]), refused("unknown operation 'no.such'")),
    ("bad-args-before-unknown-op", raw_ops([{"op": "todoist.tasks", "args": {"bogus": 1}}, {"op": "no.such"}]),
     refused("todoist.tasks: unknown argument 'bogus'")),
    ("unknown-op-before-bad-args", raw_ops([{"op": "no.such"}, {"op": "todoist.tasks", "args": {"bogus": 1}}]),
     refused("unknown operation 'no.such'")),
    ("good-then-failing-adapter", raw_ops([LINK, TASKS]),
     refused(f"{LINK_URL}\n{NO_TODOIST}\n(step 2 of 2 failed; 1 done before it, 0 not run)")),
    ("failing-adapter-then-good", raw_ops([TASKS, LINK]), refused(f"{NO_TODOIST}\n(step 1 of 2 failed; 0 done before it, 1 not run)")),
    ("good-then-missing-argument", raw_ops([LINK, {"op": "maps.link", "args": {}}]),
     refused(f"{LINK_URL}\n✗ maps.link: missing query\n(step 2 of 2 failed; 1 done before it, 0 not run)")),
    ("good-then-origin-refusal", raw_ops([LINK, {"op": "device.state", "args": {}}]), refused(PHONE)),
    ("good-then-checkout-refusal", raw_ops([LINK, {"op": "checkout.flows", "args": {}}]), refused(OWN_CHAT)),
    ("two-good-ops", raw_ops([LINK, LINK]), {"ok": True, "text": f"{LINK_URL}\n{LINK_URL}"}),
    # --- adapters that are not set up (the op runs, the adapter says so)
    ("todoist-off", raw_ops([TASKS]), refused(NO_TODOIST)),
    ("gmail-off", raw_ops([{"op": "gmail.search", "args": {"query": "x"}}]),
     refused("✗ gmail.search: Gmail isn't set up yet (GMAIL_CLIENT_ID/SECRET and `ampi-tools gmail-login`)")),
    ("gmail-send-off", raw_ops([{"op": "gmail.send", "args": {"to": "a@b.c", "subject": "s", "body": "b"}}]),
     refused("Gmail isn't set up yet (GMAIL_CLIENT_ID/SECRET and `ampi-tools gmail-login`)")),
    ("threads-off", raw_ops([{"op": "threads.profile", "args": {}}]),
     refused("✗ threads.profile: Threads isn't set up yet (THREADS_APP_ID/SECRET and `ampi-tools threads-login`)")),
    ("instagram-off", raw_ops([{"op": "instagram.profile", "args": {}}]),
     refused("✗ instagram.profile: Instagram isn't set up yet (INSTAGRAM_APP_ID/SECRET and `ampi-tools instagram-login`)")),
    ("calendar-off", raw_ops([{"op": "calendar.calendars", "args": {}}]), refused(f"✗ calendar.calendars: {GOOGLE}")),
    ("drive-off", raw_ops([{"op": "drive.list", "args": {}}]), refused(f"✗ drive.list: {GOOGLE}")),
    ("contacts-off", raw_ops([{"op": "contacts.search", "args": {}}]), refused(f"✗ contacts.search: {GOOGLE}")),
    ("docs-off", raw_ops([{"op": "docs.read", "args": {}}]), refused(f"✗ docs.read: {GOOGLE}")),
    # --- ops for the owner's own chat, asked by a process outside any run ("unknown")
    ("device-read", raw_ops([{"op": "device.state", "args": {}}]), refused(PHONE)),
    ("device-write", raw_ops([{"op": "device.tap", "args": {}}]), refused(PHONE)),
    ("phone", raw_ops([{"op": "phone.status", "args": {}}]),
     refused("the phone is only for the owner's own chat (watchers report in Telegram)")),
    ("phone-write", raw_ops([{"op": "phone.alarm", "args": {}}]),
     refused("the phone is only for the owner's own chat (watchers report in Telegram)")),
    ("checkout", raw_ops([{"op": "checkout.flows", "args": {}}]), refused(OWN_CHAT)),
    ("payment", raw_ops([{"op": "checkout.pay", "args": {}}]), refused(OWN_CHAT)),
    ("personal-info", raw_ops([{"op": "info.fields", "args": {}}]), refused(OWN_CHAT)),
    ("payment-log", raw_ops([{"op": "payment.log", "args": {}}]), refused(OWN_CHAT)),
    ("feeds", raw_ops([{"op": "feeds.list", "args": {}}]), refused("feeds are read only in the owner's own chat and by their approved watchers")),
    ("wolt", raw_ops([{"op": "wolt.venues", "args": {}}]),
     refused("Wolt on Ampi's phone is only for the owner's own chat and approved watchers")),
    ("wolt-order", raw_ops([{"op": "wolt.order", "args": {}}]),
     refused("changing anything in Wolt on Ampi's phone is only for the owner's own chat")),
    ("firefox", raw_ops([{"op": "firefox.back", "args": {}}]), refused("Firefox on Ampi's phone is only for the owner's own chat")),
    ("signin", raw_ops([{"op": "signin.connections", "args": {}}]), refused("saved logins are only for the owner's own chat")),
    ("social-web", raw_ops([{"op": "igweb.feed", "args": {}}]), refused(SOCIAL)),
    ("social-web-threads", raw_ops([{"op": "thweb.feed", "args": {}}]), refused(SOCIAL)),
    ("social-app", raw_ops([{"op": "igapp.feed", "args": {}}]), refused(SOCIAL)),
    ("gmail-download-from-unknown", raw_ops([{"op": "gmail.download", "args": {"id": "abc", "number": 1}}]),
     refused("files from emails are only for the owner's own chat")),
    # --- for watchers only
    ("youtube-ids", raw_ops([{"op": "youtube.ids", "args": {}}]),
     refused("youtube.ids/youtube.show are for watchers; use `youtube feed` / `youtube video`")),
    ("gmail-meta", raw_ops([{"op": "gmail.meta", "args": {}}]),
     refused("youtube.ids/youtube.show are for watchers; use `youtube feed` / `youtube video`")),
    # --- ops that answer without any adapter
    ("telegram-log", raw_ops([{"op": "telegram.log", "args": {}}]), {"ok": True, "text": "No Telegram writes yet."}),
    # --- other commands' arguments
    ("approvals-status-bad-id", {"cmd": "approvals.status", "id": "1"}, refused("bad id")),
    ("approvals-status-bool-id", {"cmd": "approvals.status", "id": True}, refused("bad id")),
    ("approvals-status-no-id", {"cmd": "approvals.status"}, refused("bad id")),
    ("approvals-status-unknown-id", {"cmd": "approvals.status", "id": 99}, refused("no such request")),
    ("unknown-command", {"cmd": "no.such"}, refused("unknown command 'no.such'")),
    ("unknown-hub-command", {"cmd": "hub.nothing"}, refused("unknown command 'hub.nothing'")),
]


def test_the_refused_request_table(tools):
    mismatches = []
    for name, request, expected in TABLE:
        got = tools.call(request)
        if got != expected:
            mismatches.append(f"{name}:\n    asked    {json.dumps(request)[:150]}\n    expected {expected}\n    got      {got}")
    assert not mismatches, "\n".join(mismatches)
    assert tools.proc.alive()


def test_every_refusal_is_one_object_with_ok_false_and_an_error_text():
    for name, _, expected in TABLE:
        if expected.get("ok") is False:
            assert set(expected) == {"ok", "error"} and isinstance(expected["error"], str), name


def test_an_op_that_is_not_an_object_or_has_no_name_is_refused(tools):
    for ops in ([1], [{"args": {}}], ["todoist.tasks"]):
        reply = tools.call(raw_ops(ops))
        assert reply["ok"] is False and isinstance(reply["error"], str) and reply["error"], ops
    assert tools.call(run_ops(LINK)) == {"ok": True, "text": LINK_URL}


def test_quirk_an_unnamed_op_is_refused_with_the_python_repr_of_what_was_sent(tools):
    """"unknown operation " plus Python's repr: 1 for the bare number 1, None for an object without "op"."""
    assert tools.call(raw_ops([1])) == refused("unknown operation 1")
    assert tools.call(raw_ops([{"args": {}}])) == refused("unknown operation None")


def test_quirk_an_op_name_that_is_not_text_is_answered_with_the_python_exception(tools):
    """Python today: `o.get("op") not in OPS` on an unhashable name raises inside the handler, which answers with the
    exception text instead of a refusal. Pinned so the port decides on purpose."""
    reply = tools.call(raw_ops([{"op": ["todoist.tasks"]}]))
    assert reply == {"ok": False, "error": "TypeError: unhashable type: 'list'"}
    assert tools.call(raw_ops([{"op": 5}])) == refused("unknown operation 5")
    assert tools.call(run_ops(LINK)) == {"ok": True, "text": LINK_URL}  # (still serving)
