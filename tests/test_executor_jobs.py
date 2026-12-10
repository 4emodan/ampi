"""The front's job numbers, what an executor job leaves behind, the hub's modes before the first change on the phone, and
the other changes of the split of stage 3a. Same tests in one process and over the link (AMPI_TEST_LINK=1)."""
import asyncio
import json

import pytest
from pause_util import Hold, executor_of
from test_ampi_tools import tools  # noqa: F401 (tools: fixture)

from ampi_tools.ops import ToolError

ADD = [{"op": "todoist.add", "args": {"content": "Buy milk"}}]


def go(coro):
    return asyncio.run(coro)


def test_a_job_number_is_the_fronts_and_is_used_once(tools):
    d, _, _ = tools()

    async def main():
        await d.x.validate(5, ops=ADD)
        with pytest.raises(ToolError, match="in use"):
            await d.x.validate(5, ops=ADD)
        with pytest.raises(ToolError, match="in use"):
            await d.x.adopt(5, ADD)
        await d.x.end(5)
        assert (await d.x.validate(5, ops=ADD))["job"] == 5  # (ended: the number is free again)

    go(main())


@pytest.mark.parametrize("how", ["handle", "run"])
def test_a_job_whose_caller_leaves_before_the_answer_is_ended(tools, how):
    """The caller of a request (a sign-in's command that went away) is cancelled after the executor made the job and
    before the front had the answer: the front chose the job's number, so it still ends it."""
    d, _, _ = tools()

    async def main():
        hold = Hold(d, "validate" if how == "handle" else "adopt", after=True)
        task = asyncio.create_task(d.handle({"cmd": "run", "ops": ADD}, 1) if how == "handle" else
                                   d.run([{"op": "todoist.add", "args": {"content": "x"}}], None, origin="private"))
        await hold.held()
        assert executor_of(d).jobs  # (made over there)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    go(main())
    assert executor_of(d).jobs == {}


def test_a_request_line_goes_to_the_executor_as_it_is(tools):
    """`handle` has the line a connection read; the executor gets it whole and the answer is the request's own."""
    d, td, _ = tools()
    line = json.dumps({"cmd": "run", "ops": ADD}).encode()
    resp = go(d.handle(json.loads(line), 1, line=line))
    assert resp["ok"]
    big = json.dumps({"cmd": "run", "ops": [{"op": "todoist.add", "args": {"content": "я" * 600_000}}]},
                     ensure_ascii=False).encode()
    resp = go(d.handle(json.loads(big), 1, line=big))
    assert not resp["ok"] and "link" not in resp["error"]


# --- the hub's modes before the first change on the phone ----------------------------------------------------------------

@pytest.mark.parametrize("linked", [False, True])
def test_a_stricter_phone_mode_survives_a_restart_and_nothing_is_accepted_before_it_is_known(tmp_path, linked):
    """After a restart the executor knows only config.toml's modes. Until the front has given it the hub's, every device
    change is refused (so an app made stricter in the hub never falls back to config.toml's looser mode), adopting a phone
    included; once it has them, the stricter mode holds."""
    from link_mode import LinkedExecutor
    from test_device import FakePhone, WOLT
    from ampi_tools import ops_device as dev
    from ampi_tools.executor import Executor
    from ampi_tools.ops import Approvals, Policy, Services
    from ampi_tools.permissions import Permissions
    from ampi_tools.server import Daemon

    perms = Permissions(tmp_path / "p.sqlite3")
    perms.set_device_modes({WOLT: ["full", "off"]}, "hub", {WOLT: "full"})  # (the owner switched it off in the hub)
    phone = FakePhone()
    services = Services(device_side=dev.DeviceSide(phone, dev.DeviceRules.parse({"apps": {WOLT: "full"}})))
    x = Executor(services, Policy())  # (as after a restart: no modes yet)

    async def trusted(pid):
        return False

    d = Daemon(None, Approvals(tmp_path / "a.sqlite3"), Policy(), trusted, permissions=perms,
               executor=LinkedExecutor(x) if linked else x, hello=x.hello())
    opening = [{"op": "device.open", "args": {"app": WOLT}}]

    async def main():
        with pytest.raises(ToolError, match="isn't ready yet"):
            await d.run(opening, None, origin="private")
        job = (await d.x.validate(7, ops=[{"op": "device.adopt", "args": {"serial": "ABC123"}}]))["job"]
        with pytest.raises(ToolError, match="isn't ready yet"):
            await d.x.execute(job, mode="approved", approval_id=1)
        assert phone.acted() == []
        await d.start()  # (the hub's modes are given: the front's first step)
        with pytest.raises(ToolError, match="is off for Ampi"):
            await d.run(opening, None, origin="private")

    go(main())
    assert phone.acted() == []


# --- other changes of the split ----------------------------------------------------------------------------------------

def test_the_sweep_of_kept_files_only_expires_requests_when_something_is_kept(tools):
    """On main the expiry didn't run every 30 s when no request kept a file; it still doesn't."""
    d, _, _ = tools()
    calls = []
    original = d.approvals.expire
    d.approvals.expire = lambda *a, **k: (calls.append(1), original(*a, **k))[1]
    assert d._kept_tokens() == [] and calls == []
    d.approvals.add([{"op": "todoist.attach", "args": {"id": "1", "name": "map.pdf", "path": "inbox/x/map.pdf"}}],
                    "attach a file", None)
    d._kept_tokens()
    assert calls


def test_a_downloaded_files_data_is_not_copied_again_by_execute(tools, monkeypatch):
    from ampi_tools import ops
    d, _, _ = tools()
    x = executor_of(d)
    big = "QUJD" * 500_000

    async def fake(services, args):
        return {"text": "ok", "file": {"name": "a.pdf", "data": big}}

    monkeypatch.setitem(ops.OPS, "gmail.download", ops.Op("gmail.download", False, fake))

    async def main():
        for mask in (None, {"clip": False}):
            x.jobs[1] = {"ops": [{"op": "gmail.download", "args": {}}], "done": False, "notes": [], "judged": {}}
            done = await x.execute(1, mode="auto", mask=mask)
            assert done["reply"]["file"]["data"] is big  # (the very string: no copy of many MB)
            del x.jobs[1]

    go(main())
