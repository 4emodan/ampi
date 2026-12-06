"""Cases of the tools daemon's contract that are deferred on purpose (docs/rust/stage0-contract-harness.md, section 11 R6).

They need Gmail and Todoist HTTP fakes and base-URL seams in production code, which belong with the daemon's call-point
preparation in stage 3. Listed here so the gap shows up in every run.
"""

from __future__ import annotations

import pytest

DEFERRED = pytest.mark.skip(reason="deferred to stage 3 preparation (design R6)")


@DEFERRED
def test_refused_request_table_on_the_keeper_path():
    """watch.* requests (propose, get, list, status, delete, space_get/put, audit, run, settings): today's first error each."""


@DEFERRED
def test_approval_text_of_a_gmail_send_reply():
    """The exact summary and card of a `gmail.send` that replies to a thread (needs a Gmail HTTP fake)."""


@DEFERRED
def test_approval_text_of_a_todoist_move():
    """The exact summary of a `todoist.move` (resolves project and section names through Todoist's API)."""


@DEFERRED
def test_reply_to_route_check():
    """A reply whose Reply-To differs from the sender: today's refusal or warning (needs a Gmail HTTP fake)."""


@DEFERRED
def test_cap_is_checked_before_prepare():
    """With the pending cap reached, a critical request is refused before any adapter call is made to prepare it (needs an
    adapter fake that records calls)."""


@pytest.mark.skip(reason="listed gap: needs the phone gateway (signin.* asks the owner on Ampi's phone)")
def test_signin_is_cancelled_when_the_caller_disconnects():
    """A `signin.*` op ends when the command that asked for it is gone (Daemon._while_there)."""
