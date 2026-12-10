"""The executor's own rules (src/ampi_tools/executor.py): jobs, views, modes. Run in one process and over the link."""
import asyncio
import base64

import pytest
from test_ampi_tools import tools, writes  # noqa: F401 (tools: fixture)

from ampi_tools.ops import ToolError


def go(coro):
    return asyncio.run(coro)


ADD = [{"op": "todoist.add", "args": {"content": "Buy milk"}}]


def test_a_view_leaves_out_the_data_of_an_upload(tools):
    d, _, _ = tools()
    ops = [{"op": "todoist.attach", "args": {"id": "1", "name": "map.pdf", "path": "inbox/x/map.pdf",
                                             "data": base64.b64encode(b"%PDF-1.4").decode()}}]
    made = go(d.x.validate(1, ops=ops))
    assert "data" not in made["view"][0]["args"] and made["view"][0]["args"]["name"] == "map.pdf"


def test_execute_needs_a_known_mode_and_runs_a_job_once(tools):
    d, td, _ = tools()

    async def main():
        job = (await d.x.validate(1, ops=ADD))["job"]
        for bad in (None, "", "manual"):
            with pytest.raises(ToolError, match="bad mode"):
                await d.x.execute(job, mode=bad)
        assert writes(td) == []
        done = await d.x.execute(job, mode="auto")
        assert done["success"]
        with pytest.raises(ToolError, match="executed already"):
            await d.x.execute(job, mode="auto")
        with pytest.raises(ToolError, match="approval_id"):
            await d.x.execute(stored='[{"op": "todoist.add", "args": {"content": "x"}}]', mode="approved")

    go(main())
    assert writes(td) == [("POST", "/tasks")]


def test_a_finished_job_is_gone(tools):
    d, _, _ = tools()

    async def main():
        job = (await d.x.validate(1, ops=ADD))["job"]
        await d.x.end(job)
        with pytest.raises(ToolError):
            await d.x.execute(job, mode="auto")

    go(main())
