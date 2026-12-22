"""1.72.0, the Logs page in a browser: the problems first, one time for the whole page, readable
lines, repeated errors in one row, live lines that do not move what is being read.

The server's answers are made here (problems, lines); the live messages come through the real stream."""
import asyncio
import datetime as dt
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402
from test_browser import DB, ROOT, TestHub, _serve  # noqa: E402

WHY = "the VPN is not connected"


def problem(title, key, *, ago=3600, last=1800, count=5, active=False, names=(), **more):
    now = time.time()
    return {"kind": "other", "title": title, "detail": "", "rule": None, "tag": None, "server": None, "count": count,
            "first": now - ago, "last": now - last, "active": active, "names": {n: 1 for n in names}, "worst_hour": None,
            "key": key, "udp": 0, "page": None, **more}


VPN_OFF = dict(kind="vpn", detail="Sites of rule vpn_1 do not open.", rule="vpn_1", page="vpn", last=5, active=True, count=399)


def line(t, what=None, *, via="vpn_1", why=WHY, level="error", source="sing-box", msg=None, problem=None):
    """A row of GET /logs; what: a failed connection, msg: a line without a short text."""
    msg = msg or f"[{int(t * 10) % 100000} 5.0s] connection: open connection to {what} using outbound/direct[{via}-out]: no such network interface"
    clock = time.localtime(t)
    return {"router_id": 1, "t": t, "source": source, "level": level, "time": time.strftime("%H:%M:%S", clock), "msg": msg,
            "line": f"{time.strftime('%a %b %d %H:%M:%S %Y', clock)} daemon.err {source}[1]: {msg}",
            "short": {"what": what, "via": via, "why": why} if what else None, "problem": problem or (f"vpn|{via}" if what else None)}


class LoopHub(TestHub):
    def _start_router(self, row):
        self.loop = asyncio.get_running_loop()
        return super()._start_router(row)


@pytest.fixture(scope="module")
def web(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("logs")
    db = DB(tmp / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    hub = LoopHub(db, tmp / "id_ed25519", ROOT)
    srv, th, base = _serve(hub, db)
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{base}/login")
        page.fill("#user", "admin")
        page.fill("#pw", "secret-pass")
        page.click("button[type=submit]")
        page.wait_for_selector("#side a")
        yield browser, context.storage_state(), base, hub
        browser.close()
    srv.should_exit = True
    th.join(timeout=10)


class Logs:
    """The Logs page with the server's answers made here."""

    def __init__(self, web, rows=(), problems=(), switches=None, **view):
        self.browser, state, self.base, self.hub = web
        self.rows, self.problems, self.switches = list(rows), list(problems), switches or {}
        self.asked, self.asked_problems, self.answers, self.errors = [], [], [], []
        self.context = self.browser.new_context(storage_state=state, locale="en-US", **view)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.route(re.compile(r"/logs\?"), lambda r: self._answer(r, self.asked, self.lines))
        self.page.route(re.compile(r"/logs/problems"), lambda r: self._answer(r, self.asked_problems, self.found))

    def _answer(self, route, asked, make):
        asked.append({k: v[0] for k, v in parse_qs(urlparse(route.request.url).query).items()})
        body = make(asked[-1])
        if isinstance(body, str):
            route.fulfill(status=500, json={"detail": body})
        elif body is not None:
            route.fulfill(json=body)

    def lines(self, q):
        return [r for r in self.rows if q.get("problem") in (None, r["problem"]) and q.get("q", "").lower() in r["line"].lower() and r["level"] in q["level"].split(",")]

    def found(self, q):
        now = time.time()
        self.answers.append({"since": now - 86400, "until": now, "lines": 1, "problems": self.problems, "switches": self.switches})
        return self.answers[-1]

    def open(self):
        self.page.goto(f"{self.base}/#/r/1/logs")
        self.page.wait_for_selector(".loglines")
        expect(self.page.locator(".live.on").last).to_be_visible()
        return self.page

    def say(self, **msg):
        self.hub.loop.call_soon_threadsafe(self.hub.publish, {"type": "log", "router_id": 1, **msg})


@pytest.fixture
def logs(web):
    opened = []

    def make(*a, **k):
        opened.append(Logs(web, *a, **k))
        return opened[-1]
    yield make
    for x in opened:
        x.context.close()
        assert x.errors == []


def texts(page):
    return [re.sub(r"\s+", " ", t).strip() for t in page.locator(".logline .says").all_inner_texts()]


def at_end(page):
    return page.evaluate("(() => { const b = document.querySelector('.logbox'); return b.scrollHeight - b.scrollTop - b.clientHeight < 30; })()")


# --- the problems ----------------------------------------------------------------------------------

def test_the_problems_come_first_and_lead_to_their_lines_and_page(logs):
    now = time.time()
    names = [f"n{i}.example" for i in range(10)]
    many = [problem(f"Problem {i}", f"p{i}") for i in range(4)]
    x = logs([line(now - 60, "a.example:443"), line(now - 50, msg="strict guard: 3 domains", level="info", source="agent")],
             [problem("The VPN is switched off", "vpn|vpn_1", names=names, **VPN_OFF),
              problem("Server Oslo does not answer", "open|main-4-out|do not answer", count=1, udp=1, page="rules", rule="main"), *many],
             {"main": 16, "video": 1})
    page = x.open()
    card = page.locator("section[aria-label=Problems]")
    expect(card).to_contain_text("6 in this time, 1 now")
    first = card.locator(".problem").first
    expect(first).to_contain_text("The VPN is switched off now")
    expect(first).to_contain_text("Sites of rule vpn_1 do not open.")
    expect(first).to_contain_text("399 times, ")
    expect(first).to_contain_text("Sites: n0.example, n1.example, n2.example and at least 7 more")
    expect(first.locator(".dot.bad")).to_have_count(1)
    # the others are over: one line each, what and when, that opens to the rest
    lines = card.locator(".problem-line")
    expect(lines).to_have_count(5)
    assert re.fullmatch(r"Server Oslo does not answer past\s*Once, (today|yesterday) .*", lines.first.inner_text().replace("\n", " ")), lines.first.inner_text()
    expect(card.locator(".problem")).to_have_count(1)
    lines.first.click()
    expect(lines.first).to_have_attribute("aria-expanded", "true")
    past = card.locator("li").nth(1)
    expect(past.locator(".problem")).to_contain_text("Once (1 of them UDP), ")
    expect(past.locator(".problem >> text=Show lines")).to_be_visible()
    first.locator("text=and at least 7 more").click()
    expect(first).to_contain_text("n9.example")
    # the page where it is fixed
    assert first.locator("a:has-text('Open VPN')").get_attribute("href") == "#/r/1/vpn"
    assert card.locator("a:has-text('Open Rules')").get_attribute("href") == "#/r/1/rules/main"
    # five, then all of them
    expect(card.locator("li:visible")).to_have_count(5)
    card.locator("text=Show all 6").click()
    expect(card.locator("li:visible")).to_have_count(6)
    expect(card).to_contain_text("Automatic server changes (URLTest): main 16 times, video once")
    # its lines, and back
    page.click("#main .seg >> text=Errors")
    first.locator("text=Show lines").click()
    expect(page.locator(".chip")).to_contain_text("Lines about: The VPN is switched off")
    page.wait_for_function("document.querySelectorAll('.logline').length === 1")
    assert x.asked[-1]["problem"] == "vpn|vpn_1" and x.asked[-1]["level"] == "warn,error" and "q" not in x.asked[-1]
    page.click("[aria-label='Show all lines again']")
    expect(page.locator(".chip")).to_have_count(0)
    expect(page.locator("#main .seg button[aria-pressed=true]").last).to_have_text("Errors")
    assert "problem" not in x.asked[-1] and x.asked[-1]["level"] == "error"
    # the lines of the time its count is of: with new ones while it goes on, else to its last one
    since = x.answers[-1]["since"]
    first.locator("text=Show lines").click()
    page.wait_for_function("!document.querySelector('.logbox.stale')")
    assert float(x.asked[-1]["since"]) == since and float(x.asked[-1]["until"]) > now + 3600
    card.locator("text=Show lines").nth(1).click()
    expect(page.locator(".chip")).to_contain_text("Lines about: Server Oslo does not answer, ")
    page.wait_for_function("!document.querySelector('.logbox.stale')")
    assert (float(x.asked[-1]["since"]), float(x.asked[-1]["until"])) == (since, x.problems[1]["last"])
    expect(page.locator(".live").last).to_be_hidden()
    x.problems[2] |= {"title": "The VPN is not connected", "still": None}       # another VPN: nothing says that it is back
    # another time for the page ends it
    page.click("text=7 days")
    expect(page.locator(".chip")).to_have_count(0)
    page.wait_for_function("!document.querySelector('.logbox.stale')")
    assert "problem" not in x.asked[-1] and x.asked[-1]["level"] == "error"
    expect(lines.nth(1)).to_contain_text("The VPN is not connected no new errors")
    # nothing is "now" in a time that is over
    page.click("text=Custom")
    page.fill("#log-to", "2026-01-02T05:00")
    expect(card.locator(".tag, .dot.bad")).to_have_count(0)
    expect(lines).to_have_count(6)


def in_sight(page, selector):
    """Is the element's top on the screen, not covered, without any scrolling?"""
    return page.evaluate("""(s) => { const e = document.querySelector(s), r = e.getBoundingClientRect(), at = document.elementFromPoint(r.x + 5, r.y + r.height / 2);
        return scrollY === 0 && r.top >= 0 && r.bottom <= innerHeight && !!at && e.contains(at); }""", selector)


def test_the_first_lines_are_in_sight(logs):
    now = time.time()
    x = logs([line(now - 90, "a.example:443"), line(now - 80, "b.example:443", why="no answer in time")],
             [problem("The VPN is switched off", "vpn|vpn_1", names=["a.example"], **VPN_OFF),
              *(problem(f"Server City {i} of rule main does not answer", f"p{i}", names=["b.example"], detail="Some sites of rule main did not open.") for i in range(9))],
             {"main": 16}, viewport={"width": 1280, "height": 1000})
    page = x.open()
    expect(page.locator("text=Show all 10")).to_be_visible()
    assert in_sight(page, ".logline") and in_sight(page, ".logline:last-child")
    assert page.locator(".logline").first.bounding_box()["y"] < 700
    assert all(b["height"] < 45 for b in (e.bounding_box() for e in page.locator(".problem-line:visible").all()))


def test_a_past_problem_opens_with_the_keys_and_stays_open(logs):
    x = logs([line(time.time() - 90, "a.example:443")], [problem("The VPN is switched off", "vpn|vpn_1", **VPN_OFF),
              problem("One", "p1", names=["one.example"], page="usage"), problem("Two", "p2", names=["two.example"])])
    page = x.open()
    one, two = page.locator(".problem-line").first, page.locator(".problem-line").last
    page.locator("a:has-text('Open VPN')").focus()
    page.keyboard.press("Tab")
    expect(one).to_be_focused()
    page.keyboard.press("Enter")
    expect(one).to_have_attribute("aria-expanded", "true")
    expect(one).to_be_focused()
    expect(page.locator(".problems")).to_contain_text("Site: one.example")
    expect(two).to_have_attribute("aria-expanded", "false")
    # newer problems: it is still open and has the focus, and so has one that is over now
    x.problems[1]["count"] = 6
    x.say(type="logs_filled", count=1)
    expect(page.locator(".problems")).to_contain_text("6 times, ")
    expect(one).to_have_attribute("aria-expanded", "true")
    expect(one).to_be_focused()
    page.locator("[aria-label='Show lines: The VPN is switched off']").focus()
    x.problems[0]["active"] = False
    x.say(type="logs_filled", count=1)
    expect(page.locator(".problem-line")).to_have_count(3)
    expect(one).to_be_focused()
    expect(one).to_have_attribute("aria-expanded", "false")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")              # over the next line, to the button of the open one
    expect(page.locator("[aria-label='Show lines: One']")).to_be_focused()


def test_every_problem_that_goes_on_is_shown(logs):
    page = logs(problems=[problem(f"P{i}", f"p{i}", active=i < 7, last=5) for i in range(9)]).open()
    expect(page.locator("li .problem:visible")).to_have_count(7)
    expect(page.locator(".problem-line:visible")).to_have_count(0)
    page.click("text=Show all 9")
    expect(page.locator(".problem-line:visible")).to_have_count(2)
    page.click("text=Show the first 7")
    expect(page.locator(".problem-line:visible")).to_have_count(0)


def test_show_lines_is_only_the_problems_lines(logs):
    now = time.time()
    x = logs([line(now - 90, "a.example:443"), line(now - 80, "a.example:444", why="the connection was refused", problem="open|vpn_1|refuse the connection"),
              line(now - 70, msg="dns: no provider DNS fallback for server vpn_1-domain-resolver", level="warn")],
             [problem("The VPN is switched off", "vpn|vpn_1", **VPN_OFF)])
    page = x.open()
    expect(page.locator(".logline")).to_have_count(3)
    page.click("text=Show lines")
    expect(page.locator(".chip")).to_be_visible()
    expect(page.locator(".logline")).to_have_count(1)
    x.say(**line(now - 2, "a.example:445", why="the connection was refused", problem="open|vpn_1|refuse the connection"))
    x.say(**line(now - 1, "c.example:443"))
    expect(page.locator(".logline")).to_have_count(2)
    assert texts(page) == [f"a.example:443 via vpn_1: {WHY}", f"c.example:443 via vpn_1: {WHY}"]


def test_no_problems_is_one_calm_line(logs):
    page = logs().open()
    expect(page.locator(".no-problems")).to_have_text("No problems in this time")
    expect(page.locator(".loglines")).to_have_text("No lines in this time. New lines arrive while the router is connected.")


def test_a_failed_answer_says_so_and_can_be_tried_again(logs):
    x = logs([line(time.time() - 9, "a.example:443")])
    x.found, x.lines, good = (lambda q: "it broke"), (lambda q: "it broke too"), (x.found, x.lines)
    page = x.open()
    expect(page.locator(".problems")).to_contain_text("The problems could not be loaded")
    expect(page.locator(".loglines")).to_contain_text("it broke too")
    x.found, x.lines = good
    page.locator(".loglines >> text=Try again").click()
    expect(page.locator(".logline")).to_have_count(1)
    expect(page.locator(".problems")).to_contain_text("it broke")           # each part by itself
    page.locator(".problems >> text=Try again").click()
    expect(page.locator(".no-problems")).to_be_visible()


# --- one time for the whole page -----------------------------------------------------------------

def test_one_time_for_problems_and_lines(logs):
    x = logs()
    page = x.open()
    now = time.time()
    for name, hours in ((None, 24), ("Last hour", 1), ("7 days", 168)):
        if name:
            seen = len(x.asked)
            page.click(f"text={name}")
            page.wait_for_function("!document.querySelector('.logbox.stale, .problems.stale')")
            assert len(x.asked) > seen
        for q in (x.asked[-1], x.asked_problems[-1]):
            assert abs(float(q["since"]) - (now - hours * 3600)) < 60
        # an end after now: without one the server answers with the oldest lines
        assert float(x.asked[-1]["until"]) > now and "until" not in x.asked_problems[-1]
    expect(page.locator("#log-from")).to_be_hidden()
    page.click("text=Custom")
    expect(page.locator("#log-from")).to_be_visible()
    page.fill("#log-from", "2026-01-02T03:04")
    page.fill("#log-to", "2026-01-02T05:00")
    page.wait_for_function("!document.querySelector('.logbox.stale, .problems.stale')")
    assert {k: x.asked[-1][k] for k in ("since", "until")} == x.asked_problems[-1]
    assert float(x.asked[-1]["until"]) - float(x.asked[-1]["since"]) == 116 * 60
    expect(page.locator("text=The end is before the start")).to_be_hidden()
    page.fill("#log-from", "")                             # no start: the first stored line, for the problems too
    page.wait_for_function("!document.querySelector('.logbox.stale, .problems.stale')")
    assert "since" not in x.asked[-1] and x.asked_problems[-1]["since"] == "0"
    page.fill("#log-from", "2026-01-02T03:04")
    page.fill("#log-to", "2026-01-01T05:00")
    expect(page.locator("text=The end is before the start")).to_be_visible()


def test_a_slow_answer_does_not_replace_a_newer_one(logs):
    x = logs()
    held = []
    now = time.time()

    def slow(route):
        hour = now - float(parse_qs(urlparse(route.request.url).query)["since"][0]) < 7200
        name = "hour" if hour else "week"
        body = ([line(now - 5, f"{name}.example:443")] if "problems" not in route.request.url
                else x.found({}) | {"problems": [problem(f"Problem of the {name}", "q")]})
        if hour:
            held.append((route, body))
        else:
            route.fulfill(json=body)
    x.problems = [problem(f"Old {i}", f"o{i}") for i in range(6)]
    page = x.open()
    expect(page.locator(".problems li:visible")).to_have_count(5)
    page.route(re.compile(r"/logs(\?|/problems)"), slow)
    page.click("text=Last hour")
    page.click("text=Show all 6")                    # what is still shown works meanwhile
    expect(page.locator(".problems li:visible")).to_have_count(6)
    page.click("text=7 days")
    expect(page.locator(".loglines")).to_contain_text("week.example")
    assert len(held) == 2
    for route, body in held:
        route.fulfill(json=body)
    page.wait_for_timeout(300)
    assert "week.example" in page.inner_text(".loglines") and "Problem of the week" in page.inner_text(".problems")
    assert "hour" not in page.inner_text(".loglines") + page.inner_text(".problems")


# --- the lines --------------------------------------------------------------------------------------

def test_repeated_errors_are_one_row_also_with_others_in_between(logs):
    t = int(time.time()) - 3600
    move = "outbound/urltest[main-urltest-out]: switched from outbound main-{}-out to main-{}-out"
    rows = []
    for i in range(41):                         # two kinds take turns for 400 seconds
        rows += [line(t + i * 10, "a.example:443"),
                 line(t + i * 10 + 1, "a.example", why=f"no DNS answer ({i + 2} more failed in 10s)")]
    rows += [line(t + 500 + i, msg=move.format(*m), level="warn") for i, m in enumerate(((1, 2), (2, 1), (1, 2), (1, 2)))]
    page = logs(reversed(rows)).open()          # (in time order, whatever the answer's order is)
    assert texts(page) == ["a.example:443 via vpn_1: the VPN is not connected", "a.example via vpn_1: no DNS answer"] * 2 + [
        move.format(1, 2), move.format(2, 1), move.format(1, 2)]
    clock = lambda s: time.strftime("%H:%M:%S", time.localtime(s))  # noqa: E731
    first, second, third = (page.locator(".logline").nth(i) for i in (0, 1, 2))
    # 5 minutes from the row's first line, then a new row
    expect(first.locator(".when")).to_have_text(f"{clock(t)} – {clock(t + 300)}")
    expect(first.locator(".pill")).to_have_text("×31")
    expect(second.locator(".pill")).to_have_text("×31")
    expect(third.locator(".when")).to_have_text(f"{clock(t + 310)} – {clock(t + 400)}")
    expect(page.locator(".logline").last.locator(".pill")).to_have_text("×2")
    assert [m.strip() for m in page.locator(".mark .sr").all_inner_texts()] == ["Error"] * 4 + ["Warning"] * 3


def test_sing_boxs_connection_id_is_only_in_the_whole_line(logs):
    now = time.time()
    page = logs([line(now - 90 + i, msg=f"[{i} {took}] connection: closed {'abcd'[i]}") for i, took in enumerate(("120ms", "2.5s", "5m10s", "1h2m"))]).open()
    assert texts(page) == [f"connection: closed {c}" for c in "abcd"]


def test_a_row_opens_to_the_whole_line_with_mouse_and_keys(logs):
    now = time.time()
    rows = [line(now - 90, "a.example:443", via="direct"), line(now - 80, "b.example:443", via=None, why=None), line(now - 70, "b.example:443", via=None, why=None)]
    x = logs(rows)
    page = x.open()
    assert texts(page) == ["a.example:443 directly: the VPN is not connected", "b.example:443"]
    heads = page.locator(".loghead")
    heads.first.click()
    expect(heads.first).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".logfull pre")).to_have_text(rows[0]["line"])
    expect(page.locator(".logfull button")).to_have_text("Copy")
    heads.first.click()
    expect(page.locator(".logfull")).to_have_count(0)
    # one stop for Tab, the arrow keys go through the rows
    assert page.locator(".loghead[tabindex='0']").count() == 1
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    expect(heads.last).to_be_focused()
    expect(page.locator(".logfull pre")).to_have_text(rows[2]["line"])
    expect(page.locator(".logfull")).to_contain_text("The newest of 2 lines like it")
    page.keyboard.press(" ")
    expect(heads.last).to_have_attribute("aria-expanded", "false")


def test_a_row_is_copied(logs):
    x = logs([line(time.time() - 9, "a.example:443")])
    x.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page = x.open()
    page.click(".loghead")
    page.click(".logfull button")
    expect(page.locator("#toast")).to_have_text("Line copied")
    assert page.evaluate("navigator.clipboard.readText()") == x.rows[0]["line"]


def test_the_filters(logs):
    now = time.time()
    x = logs([line(now - 9, "a.example:443")])
    page = x.open()
    page.select_option("select[aria-label=Source]", "sing-box")
    page.check("text=Unimportant lines")
    page.fill("[placeholder='Search the lines']", "nothing")
    expect(page.locator(".loglines")).to_have_text("No line matches these filters.")
    q = x.asked[-1]
    assert (q["source"], q["q"], q["level"]) == ("sing-box", "nothing", "debug,info,warn,error,noise")
    # the same lines as a file
    page.click("button:has-text('More')")
    page.route(re.compile(r"/logs\.txt"), lambda r: r.fulfill(body="x", headers={"Content-Disposition": "attachment; filename=a.txt"}))
    with page.expect_download() as d:
        page.click("a:has-text('Download')")
    url = parse_qs(urlparse(d.value.url).query)
    assert (url["source"], url["q"]) == (["sing-box"], ["nothing"]) and "since" in url
    expect(page.locator("#log-menu")).to_be_hidden()


def test_the_menu_the_report_and_the_routers_own_log(logs):
    x = logs([line(time.time() - 9, "stored.example:443")])
    page = x.open()
    more = page.locator("button:has-text('More')")
    more.click()
    page.keyboard.press("Escape")
    expect(page.locator("#log-menu")).to_be_hidden()
    expect(more).to_be_focused()
    more.click()
    page.click("text=Support report")
    link = page.locator(".dialog a:has-text('Download')")
    assert link.get_attribute("href") == "/api/routers/1/support-report"
    page.fill("#report-at", "2026-01-02T03:04")
    assert re.fullmatch(r"/api/routers/1/support-report\?at=\d+", link.get_attribute("href"))
    page.keyboard.press("Escape")
    own = [{k: v for k, v in line(time.time() - i, f"{n}.example:443").items() if k not in ("t", "short")} for n, i in (("own", 70), ("two", 60))]
    page.route(re.compile(r"/logs/recent"), lambda r: r.fulfill(json=own))
    more.click()
    page.click("text=Read the router's log now")
    expect(page.locator(".chip")).to_contain_text("The router's own log, read at")
    expect(page.locator(".logline")).to_have_count(2)
    page.fill("[placeholder='Search the lines']", "own.example")           # the filters work here too
    expect(page.locator(".logline")).to_have_count(1)
    page.fill("[placeholder='Search the lines']", "")
    page.click("[aria-label='Back to the stored lines']")
    expect(page.locator(".loglines")).to_contain_text("stored.example")
    expect(page.locator(".logline")).to_have_count(1)


# --- live ---------------------------------------------------------------------------------------------

def test_live_lines_do_not_move_what_is_read(logs):
    now = time.time()
    x = logs([line(now - 400 + i, msg=f"line {chr(97 + i % 26)}{chr(97 + i // 26)}", level="info", source="agent") for i in range(60)]
             + [line(now - 60, "a.example:443")])
    page = x.open()
    assert at_end(page)
    # another kind and the same error again: one new row, the old row counts in place, the end stays in sight
    x.say(**line(now, msg="something else", level="info", source="agent"))
    expect(page.locator(".logline")).to_have_count(62)
    page.evaluate("document.querySelectorAll('.logline')[60].kept = true")
    x.say(**line(now, "a.example:443"))
    row = page.locator(".logline", has_text="a.example")
    expect(row.locator(".pill")).to_have_text("×2")
    assert page.evaluate("document.querySelectorAll('.logline')[60].kept")
    assert at_end(page)
    # a row is open: it stays open and where it is, the new rows are announced
    row.locator(".loghead").click()
    top = page.evaluate("document.querySelector('.logbox').scrollTop")
    for i in range(3):
        x.say(**line(now, f"new{'xyz'[i]}.example:443"))
    x.say(**line(now, "a.example:443"))
    expect(row.locator(".pill")).to_have_text("×3")
    expect(row.locator(".logfull")).to_be_visible()
    assert page.evaluate("document.querySelector('.logbox').scrollTop") == top
    page.click("text=3 new lines below")
    expect(page.locator(".logfull")).to_have_count(0)
    assert at_end(page)
    # scrolled up
    page.evaluate("document.querySelector('.logbox').scrollTop = 100")
    expect(page.locator(".card-foot .live")).to_have_text("paused while you read")
    x.say(**line(now, "later.example:443"))
    expect(page.locator("text=1 new line below")).to_be_visible()
    assert page.evaluate("document.querySelector('.logbox').scrollTop") == 100
    page.evaluate("document.querySelector('.logbox').scrollTop = 1e6")
    expect(page.locator(".card-foot .live")).to_have_text("live")
    # text is selected
    page.evaluate("getSelection().selectAllChildren(document.querySelector('.logline:last-child .says'))")
    x.say(**line(now, "selected.example:443"))
    expect(page.locator("text=1 new line below")).to_be_visible()
    assert "later.example" in page.evaluate("String(getSelection())")
    page.click("text=1 new line below")
    # Follow is off
    page.uncheck("text=Follow")
    x.say(**line(now, "off.example:443"))
    expect(page.locator("text=1 new line below")).to_be_visible()
    # a line the filters hide is not shown
    x.say(**line(now, msg="routine", level="noise", source="agent"))
    x.say(**line(now, "last.example:443"))
    expect(page.locator(".loglines")).to_contain_text("last.example")
    assert "routine" not in page.inner_text(".loglines")


def test_a_live_line_during_a_load_is_not_lost(logs):
    now = time.time()
    x = logs([line(now - 60, "stored.example:443")])
    page = x.open()
    held = []
    page.route(re.compile(r"/logs\?"), held.append)
    page.click("#main .seg >> text=Errors")
    page.wait_for_timeout(200)
    twice, once = line(now, "both.example:443"), line(now, "live.example:443")
    x.say(**twice)
    x.say(**once)
    page.wait_for_timeout(300)
    held[0].fulfill(json=[*x.rows, twice])                 # stored before the answer, and live too
    expect(page.locator(".loglines")).to_contain_text("live.example")
    assert [t.split(" ")[0] for t in texts(page)] == ["stored.example:443", "both.example:443", "live.example:443"]
    expect(page.locator(".logline .pill:visible")).to_have_count(0)


def test_filled_lines_load_problems_and_lines_again(logs):
    now = time.time()
    x = logs([line(now - 60, "a.example:443")])
    page = x.open()
    expect(page.locator(".no-problems")).to_be_visible()
    x.rows.append(line(now - 7000, "missed.example:443"))
    x.problems.append(problem("The VPN was switched off", "vpn|vpn_1"))
    x.say(type="logs_filled", router_id=2)                 # another router's
    x.say(type="logs_filled", count=1)
    expect(page.locator(".problems")).to_contain_text("The VPN was switched off")
    expect(page.locator(".loglines")).to_contain_text("missed.example")
    assert texts(page)[0].startswith("missed.example")
    assert (len(x.asked), len(x.asked_problems)) == (2, 2)
    # while a row is read the lines wait
    page.locator(".loghead").first.click()
    x.rows.append(line(now - 6000, "more.example:443"))
    x.say(type="logs_filled", count=1)
    page.click("text=Show new lines")
    expect(page.locator(".loglines")).to_contain_text("more.example")
    # the live stream was away for a while: the same
    x.rows.append(line(now - 5000, "break.example:443"))
    page.evaluate("""async () => { const { S } = await import("/static/state.js");
        S.live = false; S.view.onLive(); S.live = true; S.view.onLive(); }""")
    expect(page.locator(".loglines")).to_contain_text("break.example")
    assert len(x.asked_problems) == 4


def test_live_errors_load_the_problems_at_most_every_30_seconds(logs):
    x = logs()
    x.page.clock.install()
    page = x.open()
    expect(page.locator(".no-problems")).to_be_visible()
    assert len(x.asked_problems) == 1
    page.click("#main .seg >> text=Errors")
    for i in range(5):
        x.say(**line(time.time(), msg="a warning", level="warn"))          # (the filter hides it, the problems count it)
    x.say(**line(time.time(), "a.example:443"))
    expect(page.locator(".logline")).to_have_count(1)
    page.clock.run_for(20000)
    assert len(x.asked_problems) == 1
    x.problems.append(problem("New", "a.example", last=5, active=True))
    page.clock.run_for(11000)
    expect(page.locator(".problem")).to_contain_text("now")
    assert len(x.asked_problems) == 2
    # no line for a while: "now" ends without one
    x.problems[0] = problem("New", "a.example")
    page.clock.run_for(61000)
    expect(page.locator(".problem-line")).to_contain_text("past")
    assert len(x.asked_problems) == 3
    page.clock.run_for(120000)
    assert len(x.asked_problems) == 3


# --- a phone, the dark mode ----------------------------------------------------------------------------

def test_a_phone_needs_no_sideways_scrolling(logs):
    now = time.time()
    long = "a-very-long-name-of-a-host-without-any-space-in-it." * 3 + "example:443"
    x = logs([line(now - 60, long), line(now - 50, msg="x" * 400, level="info", source="podkop")],
             [problem("The VPN is switched off", "vpn|vpn_1", names=[long, "b.example"], **VPN_OFF), problem(f"podkop: {long} failed", "p", names=[long], page="usage")],
             viewport={"width": 390, "height": 844}, color_scheme="dark")
    page = x.open()
    wide = lambda: page.evaluate("Math.max(document.documentElement.scrollWidth, document.querySelector('.logbox').scrollWidth)")  # noqa: E731
    assert wide() <= 390
    page.click("text=Custom")
    page.locator(".loghead").first.click()
    page.locator(".loghead").last.click()
    expect(page.locator(".logfull")).to_have_count(2)
    page.click(".problem-line")
    expect(page.locator(".problem")).to_have_count(2)
    page.locator("text=Show lines").last.click()
    expect(page.locator(".chip")).to_be_visible()
    page.click("button:has-text('More')")
    expect(page.locator("#log-menu")).to_be_visible()
    box = page.locator("#log-menu").bounding_box()
    assert wide() <= 390 and box["x"] >= 0 and box["x"] + box["width"] <= 390


# --- with the server's own answers -----------------------------------------------------------------

def test_the_page_and_the_server_together(web):
    """Nothing made up here but the router's lines: the VPN is off, and most of its errors come from the router's buffer."""
    browser, state, base, hub = web
    now = time.time()
    msk = dt.timezone(dt.timedelta(hours=3))
    raw = lambda i: (f"{dt.datetime.fromtimestamp(now - 100 + i, msk):%a %b %d %H:%M:%S %Y} daemon.err sing-box[1]: ERROR[9] [{i} 14ms] connection: "  # noqa: E731
                     f"open connection to s{i % 2}.example.com:443 using outbound/direct[vpn_1-out]: lookup s.example.com: "
                     "dial udp 192.0.2.60:53: route ip+net : no such network interface")
    hub.db.add_event(1, "vpn", {"enabled": False}, t=now - 600)
    other = [raw(i).replace("dial udp 192.0.2.60:53: route ip+net : no such network interface", why) for i, why in ((-4900, "i/o timeout"), (20, "NXDOMAIN"))]
    hub.db.add_logs(1, [(now - 5000, other[0], "sing-box", "error"), (now - 80, other[1], "sing-box", "error")])
    rt = hub.get(1)

    def live():
        hub._on_message(rt, {"type": "log", "line": raw(90)})

    def fill():
        rt.status = {"router": {"utc_offset": "+0300"}}
        count = hub.store_missed(rt, [raw(i) for i in range(91)])
        rt.status = None
        hub.publish({"type": "logs_filled", "router_id": 1, "count": count})

    context = browser.new_context(storage_state=state, locale="en-US")
    try:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{base}/#/r/1/logs")
        page.wait_for_selector(".logline")
        expect(page.locator(".live.on").last).to_be_visible()
        hub.loop.call_soon_threadsafe(live)
        expect(page.locator(".loglines")).to_contain_text(f"s0.example.com:443 via vpn_1: {WHY}")
        hub.loop.call_soon_threadsafe(fill)
        first = page.locator(".problem").first
        expect(first).to_contain_text("The VPN is switched off now")
        expect(first).to_contain_text("91 times, ")
        expect(first).to_contain_text("Sites: s0.example.com, s1.example.com")
        expect(first.locator("a")).to_have_attribute("href", "#/r/1/vpn")
        first.locator("text=Show lines").click()
        expect(page.locator(".logline")).to_have_count(2)          # the other errors of this rule are other problems
        assert sum(int(x[1:]) for x in page.locator(".logline .pill").all_inner_texts()) == 91
        assert errors == []
    finally:
        context.close()
