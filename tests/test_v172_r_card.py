"""1.72.0, the Problems card of the Logs page in use: a VPN that is still off stays in sight, no click is lost
while the problems load again, and what it says does not get old."""
import re
import time

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect  # noqa: E402
from test_v172_page import VPN_OFF, line, logs, problem, web  # noqa: E402, F401
from test_v172_server import OFF, ON, ONE, VPN_OPEN, T, _problems  # noqa: E402

SITES = [f"n{i}.example" for i in range(6)]
LINES_OF_VPN = "[aria-label='Show lines: The VPN is switched off']"


@pytest.mark.parametrize("events,still", [
    ([(T - 900, *OFF)], True),
    ([(T - 900, "vpn_down", {})], True),
    ([], None),                                          # no event: a break of less than a minute, or older than the events kept
    ([(T - 900, *OFF), (T + 60, *ON)], False),
    ([(T - 90000, *ON)], False),                         # a short break
])
def test_the_server_says_if_the_vpn_is_still_down(events, still):
    (p,) = _problems([VPN_OPEN.format("a.example.com")], events, T + 7200)
    assert (p["still"], p["active"]) == (still, False)


def test_of_another_vpn_and_of_other_problems_nothing_is_still_down():
    (p,) = _problems([VPN_OPEN.replace("vpn_1", "wg").format("a.example.com")], [], T + 7200)
    assert p["still"] is None                            # it sends no events: not known
    (p,) = _problems([ONE.format("a.example.com")])
    assert p["still"] is False


def test_a_vpn_that_is_still_down_stays_in_full_and_first(logs):  # noqa: F811
    x = logs([line(time.time() - 1800, "a.example:443")],
             [problem("Now", "n", active=True, last=5), *(problem(f"P{i}", f"p{i}", count=900) for i in range(6)),
              problem("The VPN lost its connection", "vpn|vpn_1", **VPN_OFF | {"active": False, "last": 1800, "still": True})])
    page = x.open()
    items = page.locator(".problems li")
    expect(items.nth(0)).to_contain_text("Now now")
    vpn = items.nth(1)
    expect(vpn).to_contain_text("The VPN lost its connection no new errors")
    expect(vpn).to_contain_text("Sites of rule vpn_1 do not open.")
    expect(vpn.locator("a:has-text('Open VPN')")).to_be_visible()
    expect(vpn.locator(".dot.bad")).to_have_count(1)
    expect(vpn.locator(".problem-line")).to_have_count(0)
    # it is on again: one line like the others
    x.problems[-1]["still"] = False
    x.say(type="logs_filled", count=1)
    expect(page.locator(".problem-line")).to_have_count(7)
    expect(page.locator("text=no new errors")).to_have_count(0)
    # in a time that is over nothing is "still"
    x.problems[-1]["still"] = True
    page.click("text=Custom")
    page.fill("#log-to", "2026-01-02T05:00")
    expect(page.locator(".problem-line")).to_have_count(8)


@pytest.mark.parametrize("how", ["mouse", "space"])
@pytest.mark.parametrize("what", [".problem-line", LINES_OF_VPN])
def test_a_press_during_a_reload_is_not_lost(logs, how, what):  # noqa: F811
    x = logs([line(time.time() - 90, "a.example:443")], [problem("The VPN is switched off", "vpn|vpn_1", **VPN_OFF), problem("One", "p1", count=5)])
    page = x.open()
    button = page.locator(what).first
    if how == "mouse":
        button.hover()
        page.mouse.down()
    else:
        button.focus()
        page.keyboard.down(" ")
    x.problems[1]["count"] = 6
    with page.expect_response(re.compile("/logs/problems")):
        x.say(type="logs_filled", count=1)
    page.wait_for_timeout(200)
    if how == "mouse":
        page.mouse.up()
    else:
        page.keyboard.up(" ")
    if what == ".problem-line":
        expect(button).to_have_attribute("aria-expanded", "true")
    else:
        expect(page.locator(".chip")).to_be_visible()
    page.mouse.move(1, 1)
    expect(page.locator(".problems")).to_contain_text("6 times, ")        # and the newer problems are shown after it


def test_a_pointer_that_stays_on_a_button_does_not_keep_the_card_old(logs):  # noqa: F811
    x = logs([], [problem("The VPN is switched off", "vpn|vpn_1", **VPN_OFF)])
    page = x.open()
    page.clock.install()
    page.locator(LINES_OF_VPN).hover()                   # (a phone keeps it "hovered" after a tap)
    x.problems[0]["count"] = 777
    with page.expect_response(re.compile("/logs/problems")):
        x.say(type="logs_filled", count=1)
    page.wait_for_timeout(100)
    assert "777" not in page.inner_text(".problems")
    page.clock.run_for(12000)
    expect(page.locator(".problems")).to_contain_text("777 times")


def test_the_focus_stays_in_the_problem_when_its_sites_are_shown(logs):  # noqa: F811
    page = logs([], [problem("The VPN is switched off", "vpn|vpn_1", names=SITES, **VPN_OFF)]).open()
    page.locator("text=and 3 more").focus()
    page.keyboard.press("Enter")
    expect(page.locator(".problems")).to_contain_text("n5.example")
    expect(page.locator(LINES_OF_VPN)).to_be_focused()


def test_now_ends_also_after_a_failed_reload(logs):  # noqa: F811
    x = logs([], [problem("The VPN is switched off", "vpn|vpn_1", **VPN_OFF)])
    page = x.open()
    page.clock.install()
    good, x.found = x.found, (lambda q: "it broke")
    with page.expect_response(re.compile("/logs/problems")):
        x.say(type="logs_filled", count=1)
    page.wait_for_timeout(100)
    expect(page.locator(".problems .tag.bad")).to_have_count(1)           # what was shown stays
    x.found = good
    x.problems[0] |= {"active": False, "still": False}
    page.clock.run_for(61000)
    expect(page.locator(".problems .tag.past")).to_have_text("past")
