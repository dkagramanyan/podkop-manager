"""1.72.0, the Logs page's list of lines: live lines around a slow load, a stream that was away, selected text."""
import re
import time

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_v172_page import line, logs, texts, web  # noqa: E402, F401

COUNTED = "[...document.querySelectorAll('.logline')].reduce((n, row) => n + row.group.n, 0)"


def test_live_lines_of_a_slow_load_are_counted_once(logs):  # noqa: F811
    x = logs([line(time.time() - 60, "stored.example:443")])
    page = x.open()
    held = []
    page.route(re.compile(r"/logs\?"), held.append)
    page.click("#main .seg >> text=Errors")
    page.wait_for_timeout(100)
    now = time.time()
    both = [line(now + i / 20, f"s{i % 5}.example:443") for i in range(200)]       # stored before the answer, and live
    twin = line(now + 10, msg="FATAL cannot start")
    for m in (*both, twin, {**twin, "t": now + 10.3}):              # the same text twice: only the first is in the answer
        x.say(**m)
    page.wait_for_timeout(500)
    held[0].fulfill(json=[*x.rows, *both, twin])
    expect(page.locator(".loglines")).to_contain_text("FATAL cannot start")
    page.wait_for_timeout(300)
    assert page.evaluate(COUNTED) == 1 + 200 + 2


def test_the_page_opened_without_the_stream_loads_again_when_it_is_back(logs):  # noqa: F811
    x = logs([line(time.time() - 60, "stored.example:443")])
    page = x.open()
    page.evaluate("""async () => { const { S } = await import("/static/state.js"); S.live = false; location.hash = "#/r/1/history"; }""")
    expect(page.locator(".loglines")).to_have_count(0)
    page.evaluate("location.hash = '#/r/1/logs'")
    expect(page.locator(".loglines")).to_contain_text("stored.example")
    x.rows.append(line(time.time(), "gap.example:443"))
    page.evaluate("""async () => { const { S } = await import("/static/state.js"); S.live = true; S.view.onLive(); }""")
    expect(page.locator(".loglines")).to_contain_text("gap.example")


def test_a_repeated_error_keeps_the_selected_text(logs):  # noqa: F811
    x = logs([line(time.time() - 60, "a.example", why="no DNS answer (4 more failed in 10s)")])
    page = x.open()
    expect(page.locator(".logline")).to_have_count(1)
    page.evaluate("getSelection().selectAllChildren(document.querySelector('.says'))")
    x.say(**line(time.time(), "a.example", why="no DNS answer (7 more failed in 10s)"))
    expect(page.locator(".pill")).to_have_text("×2")
    assert texts(page) == ["a.example via vpn_1: no DNS answer"]
    assert page.evaluate("String(getSelection())") == "a.example via vpn_1: no DNS answer"
