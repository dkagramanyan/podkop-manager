"""1.72.0, the lines the manager missed: a flapping stream, a read that fails, a router's clock and its reboots."""
import asyncio
import time

import pytest
from test_v172_server import _line, missed  # noqa: F401 - a fixture

from podkop_manager import hub as hub_module
from podkop_manager.agent import AgentError


def test_a_flapping_stream_does_not_read_the_buffer_at_each_start(missed, monkeypatch):  # noqa: F811
    db, hub, rt, rid, fill = missed
    monkeypatch.setattr(hub_module, "FILL_GAP", 0.5)
    rt.agent.lines = [_line(time.time() - 60)]

    async def go():
        for i in range(10):
            hub._on_message(rt, {"type": "hello"})
            await asyncio.sleep(0.02)
            if i == 0:
                rt.wake.clear()
        assert rt.agent.calls == [("logs", "5000")] and not rt.wake.is_set()       # nor is the status asked for
        rt.agent.lines = rt.agent.lines + [_line(time.time() - 5)]
        await rt.fill_task                                  # the last start is still looked after
    asyncio.run(go())
    assert len(rt.agent.calls) == 2 and len(db.logs(rid)) == 2


@pytest.mark.parametrize("answer", [AgentError("timeout", "logs took longer than 60 s"), AgentError("bad_answer", ""), None])
def test_a_read_that_fails_is_tried_again_but_not_for_ever(missed, monkeypatch, answer):  # noqa: F811
    db, hub, rt, rid, fill = missed
    monkeypatch.setattr(hub_module, "FILL_GAP", 0.01)
    answers, calls = [answer, [_line(time.time() - 60)]], []

    async def call(*args, **kwargs):
        calls.append(args)
        a = answers.pop(0) if answers else answer
        if isinstance(a, AgentError):
            raise a
        return a
    rt.agent.call = call
    assert [m["count"] for m in fill([])] == [1] and len(db.logs(rid)) == 1 and len(calls) == 2
    calls.clear()
    assert fill([]) == [] and len(calls) == hub_module.FILL_TRIES


def test_the_same_line_of_the_boot_before_is_another_line(missed):  # noqa: F811
    db, hub, rt, rid, fill = missed
    # no clock chip: each boot writes the same old time until the clock is set
    now, line = time.time(), _line(time.time() - 9 * 86400, "daemon.err podkop-agent: podkop did not start")
    db.add_logs(rid, [(now - 3600, line, "agent", "error")])
    rt.checked, rt.status["uptime"] = now + 5, 205
    assert fill([line])[-1]["count"] == 1
    assert fill() == [] and [round(now - r["t"]) for r in db.logs(rid)] == [3600, 200]


def test_lines_of_a_clock_that_was_ahead_are_not_stored_again(missed):  # noqa: F811
    db, hub, rt, rid, fill = missed
    now = time.time()
    ahead = [_line(now + 30 * 86400 + i) for i in range(3)]         # written and stored 3 days ago, the clock is right now
    db.add_logs(rid, [(now - 3 * 86400 + i, line, "agent", "info") for i, line in enumerate(ahead)])
    assert fill([*ahead, _line(now - 60)])[-1]["count"] == 1
    assert len(db.logs(rid)) == 4
