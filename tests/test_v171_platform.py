"""1.71.0: servers whose links differ at every read of the subscription, the
server's clock on the pages, alerts and messages across a restart, the login
limit behind a proxy, how long logs are kept, failed backups."""
import asyncio
import datetime as dt
import http.client
import io
import random
import re
import socket
import sqlite3
import tarfile
import threading
import time
from pathlib import Path

import asyncssh
import pytest
from fastapi.testclient import TestClient

from podkop_manager import backup, hub as hub_mod, notify, podkop, reliability, usage, web
from podkop_manager.agent import AgentError
from podkop_manager.db import DB
from podkop_manager.hub import Hub, RouterRuntime
from podkop_manager.web import create_app
from test_web import H, FakeHub

ROOT = Path(__file__).resolve().parents[1]
SUB = "https://sub.example.com/abc"


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "m.db")
    d.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    return d


async def _idle(*_a, **_k):
    pass


def _hub(db, tmp_path):
    """A hub whose loops do nothing."""
    h = Hub(db, tmp_path / "id_ed25519", ROOT)
    for loop in ("_poll_loop", "_watch_loop", "_usage_loop", "_connection_loop", "_site_loop", "_load_loop",
                 "_scheduler", "_pruner", "_backup_loop"):
        setattr(h, loop, _idle)
    return h


# --- one server, another link at every read (3x-ui picks sni, sid and spx of a REALITY link per request) ---

def reality(server, sni="a.example", sid=None, spx=None, name="n", fp="chrome"):
    sid = sid or random.choice(("01", "02", "03", "04"))
    spx = spx or "%2F" + "".join(random.choices("abcdefgh", k=15))
    return f"vless://u@{server}:443?type=tcp&security=reality&pbk=k&fp={fp}&sni={sni}&sid={sid}&spx={spx}#{name}"


def _key_rule(db, tmp_path, links, more=None):
    """A rule that takes every server of a subscription; the stub router keeps what is applied."""
    hub, rt = _hub(db, tmp_path), RouterRuntime(db.router(1), tmp_path / "id_ed25519")
    hub.routers[1] = rt
    db.set_probe_settings(1, keys=[SUB])
    db.sync_sub_keys(1, [SUB])
    kid = db.keys(1)[0]["id"]
    db.update_key(kid, links=links())
    db.set_rule_keys(1, "main", [kid])
    if more:
        db.set_rule_links(1, "main", more)
    cur = {"fingerprint": "fp", "config": {"sections": [{"name": "main", "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "urltest", "urltest_proxy_links": hub.key_rule_links(1)["main"]}}]}}
    applied = []

    async def config(_rid):
        return cur

    async def apply(_rid, _base, config, _note, _trigger):
        cur["config"] = config
        applied.append(podkop.sections_by_name(config)["main"]["options"]["urltest_proxy_links"])
        return {"version": 1}

    hub.config, hub.apply = config, apply

    def round_(new=links):
        db.update_key(kid, links=new())
        asyncio.run(hub.sync_key_rules(rt))
    return round_, applied, hub, kid


def test_links_that_differ_at_every_read_are_the_same_servers(db, tmp_path):
    random.seed(1)

    def read():
        return [reality(f"s{i}.example", sni=random.choice(("a.example", "b.example", "c.example"))) for i in range(4)]
    round_, applied, _, _ = _key_rule(db, tmp_path, read)
    for _ in range(6):
        round_()
    assert applied == []
    round_(lambda: read() + [reality("new.example")])                       # a server more
    assert len(applied) == 1 and len(applied[0]) == 5
    for _ in range(3):
        round_(lambda: read() + [reality("new.example")])
    assert len(applied) == 1
    round_(lambda: read()[1:] + [reality("new.example")])                   # a server less
    assert len(applied) == 2 and len(applied[1]) == 4 and not any("s0.example" in x for x in applied[1])


def test_two_servers_that_differ_only_by_sni_stay_two(db, tmp_path):
    random.seed(2)
    one, two = lambda: reality("front.example", sni="one.example"), lambda: reality("front.example", sni="two.example")
    round_, applied, hub, _ = _key_rule(db, tmp_path, lambda: [one(), two()])
    assert len(hub.key_rule_links(1)["main"]) == 2
    for _ in range(4):
        round_()
    assert applied == []
    round_(lambda: [one()])
    assert [["one.example" in x for x in a] for a in applied] == [[True]]
    round_(lambda: [one(), two()])
    assert len(applied) == 2 and len(applied[1]) == 2


def test_an_own_link_to_the_same_server_does_not_restart_the_loop(db, tmp_path):
    # with a random sni the subscription's link sometimes looks like the own one and sometimes not
    random.seed(3)
    round_, applied, _, _ = _key_rule(db, tmp_path, lambda: [reality("s.example", sni=random.choice(("a.example", "b.example")))],
                                      more=[reality("s.example", sni="a.example")])
    for _ in range(12):
        round_()
    assert len(applied) <= 1


def test_a_plain_tls_link_with_another_sni_is_applied(db, tmp_path):
    link = "trojan://p@s.example:443?security=tls&sni={}#n"
    round_, applied, _, _ = _key_rule(db, tmp_path, lambda: [link.format("a.example")])
    round_(lambda: [link.format("b.example")])
    assert applied == [[link.format("b.example")]]


def test_probe_rows_and_traffic_find_their_key(db, tmp_path):
    random.seed(4)
    a, b = reality("s.example", sni="a.example"), reality("s.example", sni="b.example")
    _, _, hub, kid = _key_rule(db, tmp_path, lambda: [a])
    row = {"verdict": "GOOD", "median": "0.1", "mbit": "90", "country": "DE"}
    st = {"rows": [dict(row, link=b, node="n")]}
    db.set_auto_rule(1, "main", podkop.check_auto_rule({"top": 5}))
    assert len(hub.auto_picks(1, st)["main"]["links"]) == 1
    index = usage.link_index(db.keys(1))
    assert usage.key_of(index, b) == kid and usage.key_of(index, reality("other.example")) is None
    # a key past its limit: its server is left out, whatever sni this read has
    db.update_key(kid, action="avoid", acted_until=time.time() + 3600)
    assert hub.auto_picks(1, st)["main"]["links"] == []
    # two keys with a server behind the same address: only an exact link names its key
    db.add_link_key(1, reality("s.example", sni="c.example"), "own", 0)
    index = usage.link_index(db.keys(1))
    assert usage.key_of(index, reality("s.example", sni="a.example")) == kid
    assert usage.key_of(index, reality("s.example", sni="c.example")) == db.keys(1)[1]["id"]
    assert usage.key_of(index, b) is None
    assert len(hub.auto_picks(1, st)["main"]["links"]) == 0          # (the rule takes only its key's servers)


def test_one_identity_for_marks_and_health(db, tmp_path):
    a, b = reality("s.example", sid="01", spx="x", fp="qq"), reality("s.example", sid="02", spx="y", name="renamed")
    assert podkop.server_key(a) == podkop.server_key(b) and reliability.identity(a) == reliability.identity(b)
    assert usage.norm(a) == "vless://u@s.example:443?type=tcp&security=reality&pbk=k&sni=a.example"
    # the first, middle and last parameters next to each other
    assert usage.norm("vless://u@h:1?fp=x&sid=1&security=reality&spx=2&sid=3") == "vless://u@h:1?security=reality"
    for other in (reality("s.example", sni="b.example"), reality("t.example"), a.replace("pbk=k", "pbk=z"), a.replace("u@", "v@")):
        assert podkop.server_key(a) != podkop.server_key(other) and reliability.identity(a) != reliability.identity(other)
    # sid of a link that is not REALITY belongs to the server
    assert usage.norm("vless://u@h:1?security=tls&sid=1") != usage.norm("vless://u@h:1?security=tls&sid=2")


def test_a_bad_server_mark_of_an_earlier_version_still_counts(db, tmp_path):
    old = "vless://u@s.example:443?pbk=k&security=reality&sid=01&sni=a.example&spx=%2Fabc&type=tcp"      # server_key of 1.70
    db.set_setting("bad_servers:1", {old: {"name": "n", "until": time.time() + 3600}})
    hub = _hub(db, tmp_path)

    async def go():
        hub._start_router(db.router(1))
    asyncio.run(go())
    assert list(hub.bad_servers(1)) == [podkop.server_key(reality("s.example"))]


def test_of_two_marks_for_one_server_the_longer_one_stays(db, tmp_path):
    old = "vless://u@s.example:443?pbk=k&security=reality&sid={}&sni=a.example&type=tcp"
    db.set_setting("bad_servers:1", {old.format("01"): {"until": time.time() + 3600}, old.format("02"): {"bursts": [time.time()]}})
    hub, _ = _restart(db, tmp_path)
    assert len(hub.bad_servers(1)) == 1


def test_an_update_does_not_undo_a_restored_config(db, tmp_path):
    # the rule's older list was put back on the router; what 1.70 remembered of the key's list says: do not change it
    links = [f"vless://u@s{i}.example:443?type=tcp&security=reality&pbk=k&fp=chrome&sni=a.example&sid=01&spx=%2F#n" for i in range(3)]
    round_, applied, hub, _ = _key_rule(db, tmp_path, lambda: links)
    podkop.sections_by_name(asyncio.run(hub.config(1))["config"])["main"]["options"]["urltest_proxy_links"] = links[:2]
    db.set_setting("keys_synced:1", {"main": [x.replace("&fp=chrome", "").split("#")[0] for x in links]})
    round_()
    assert applied == []


# --- the server's clock ----------------------------------------------------------------------------

@pytest.fixture
def moscow(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Moscow")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _client(tmp_path, https=False):
    db = DB(tmp_path / "w.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    c = TestClient(create_app(db, FakeHub(db), "ssh-ed25519 AAAA test", "secret-pass", secure_cookies=https),
                   base_url="https://m.example" if https else "http://m.example")
    c.db = db
    return c


def _login(c, password="secret-pass", **kw):
    return c.post("/login", data={"user": "admin", "password": password}, follow_redirects=False, **kw).headers["location"]


def test_the_pages_get_the_servers_clock(tmp_path, moscow):
    c = _client(tmp_path)
    _login(c)
    assert c.get("/api/manager").json()["utc_offset"] == 180


@pytest.fixture
def browser_page(tmp_path):
    """open(timezone): the logged-in web interface in a browser of that time zone, and its database."""
    sync = pytest.importorskip("playwright.sync_api")
    import uvicorn

    class Offline:
        async def call(self, *_a, **_k):
            raise AgentError("unreachable", "test")

    class OfflineHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = Offline()
            return rt
    db = DB(tmp_path / "b.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(create_app(db, OfflineHub(db, tmp_path / "id_ed25519", ROOT), "ssh-ed25519 AAAA test", "secret-pass"),
                                        host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    with sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001 - no browser installed here
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")

        def open_(timezone):
            page = browser.new_context(timezone_id=timezone).new_page()
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.base = base
            return page
        yield open_, db
        browser.close()
    srv.should_exit = True
    t.join(timeout=10)


def test_next_run_is_counted_on_the_servers_clock(browser_page, moscow):
    open_, db = browser_page
    at = dt.datetime.now() + dt.timedelta(hours=5, minutes=1)
    db.set_probe_settings(1, schedule=at.strftime("%H:%M"))
    db.set_setting("notify", {"webhook_url": "", "quiet": ""})
    for zone, note in (("Asia/Almaty", True), ("Europe/Moscow", False)):       # UTC+5, and the server's own
        page = open_(zone)
        page.goto(f"{page.base}/#/r/1/usage")
        page.wait_for_selector("#probe-sched")
        card = page.locator("#nightly-probe").inner_text()
        hours, minutes = map(int, re.search(r"Next run in (\d+) h (\d+) min", card).groups())
        assert 299 <= hours * 60 + minutes <= 301, card
        assert card.count("Server time, UTC+3") == (2 if note else 0)
        page.goto(f"{page.base}/#/settings")
        page.wait_for_selector("text=Quiet hours")
        assert page.locator("#main").inner_text().count("Server time, UTC+3") == (2 if note else 0)


def test_keep_logs_for_is_saved_from_the_settings_page(browser_page):
    open_, db = browser_page
    page = open_("UTC")
    page.goto(f"{page.base}/#/settings")
    page.wait_for_selector("#log-days")
    assert page.input_value("#log-days") == "14"
    page.select_option("#log-days", "3")
    page.wait_for_selector("text=Saved")
    assert db.get_setting("log_days") == 3
    page.reload()
    page.wait_for_selector("#log-days")
    assert page.input_value("#log-days") == "3"


# --- alerts after a restart ---------------------------------------------------------------------------

def _restart(db, tmp_path):
    hub, out = _hub(db, tmp_path), {}

    async def go():
        out["rt"] = hub._start_router(db.router(1))
    asyncio.run(go())
    return hub, out["rt"]


@pytest.mark.parametrize("down, up, data", [
    ("vpn_down", "vpn_up", {}), ("server_down", "server_up", {}), ("safe_mode", "safe_mode_off", {}),
    ("agent_stuck", "agent_ok", {}), ("fds_high", "fds_ok", {}), ("group_down", "group_recovered", {}),
    ("vpn_down", "vpn", {"enabled": False})])
def test_an_alert_that_was_over_does_not_come_back(db, tmp_path, down, up, data):
    db.add_event(1, down, {})
    assert _restart(db, tmp_path)[1].alert["type"] == down            # still going on: it comes back
    db.add_event(1, up, data)
    assert _restart(db, tmp_path)[1].alert is None


def test_an_alert_is_not_ended_by_another_ones_end(db, tmp_path):
    db.add_event(1, "vpn_down", {})
    db.add_event(1, "server_up", {})
    db.add_event(1, "vpn", {"enabled": True})
    assert _restart(db, tmp_path)[1].alert["type"] == "vpn_down"


def test_switching_the_vpn_off_ends_its_alert(db, tmp_path):
    hub, rt = _restart(db, tmp_path)
    hub._on_message(rt, {"type": "vpn_down", "id": "a:1", "t": 1})
    hub._on_message(rt, {"type": "vpn", "id": "a:2", "t": 2, "enabled": True})
    assert rt.alert["type"] == "vpn_down"
    hub._on_message(rt, {"type": "vpn", "id": "a:3", "t": 3, "enabled": False})
    assert rt.alert is None


def test_a_watchdog_that_recovered_while_the_manager_was_away(db, tmp_path):
    db.add_event(1, "agent_stuck", {})
    hub, rt = _restart(db, tmp_path)
    rt.status = {"daemon": {"beat": 5}, "uptime": 9999}
    hub._check_daemon(rt)
    assert rt.alert is None and [e["type"] for e in db.events(1)] == ["agent_stuck"]


# --- messages ----------------------------------------------------------------------------------------------

def test_an_alert_waiting_for_its_next_try_survives_a_stop(db, tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "send", lambda *_a: {"webhook": "webhook: down"})
    db.set_setting("notify", {"webhook_url": "http://192.0.2.9/x"})
    hub, rt = _restart(db, tmp_path)

    async def go():
        hub._event(rt, "router_offline", {"message": "x"})
        test = asyncio.create_task(hub.send_notification({"webhook_url": "x"}, "not kept"))     # (without queue)
        await asyncio.sleep(0.2)
        await hub.stop()
        test.cancel()
        await asyncio.sleep(0)
    asyncio.run(go())
    q = db.get_setting("notify_queue")
    assert [(m["message"], m["channels"]) for m in q] == [("home: the manager cannot reach the router: x", ["webhook"])]


def test_an_alert_that_is_being_sent_survives_a_stop(db, tmp_path, monkeypatch):
    go_on = threading.Event()
    monkeypatch.setattr(notify, "send", lambda *_a: go_on.wait(5) and {})        # (a connection nobody answers)
    db.set_setting("notify", {"webhook_url": "http://192.0.2.9/x"})
    hub, rt = _restart(db, tmp_path)

    async def go():
        hub._event(rt, "router_offline", {"message": "x"})
        await asyncio.sleep(0.1)
        await hub.stop()
        await asyncio.sleep(0)
        go_on.set()
    asyncio.run(go())
    assert [m["message"] for m in db.get_setting("notify_queue")] == ["home: the manager cannot reach the router: x"]


def test_the_manager_stops_although_a_page_is_open(tmp_path, monkeypatch):
    # the page's live stream never ends; the stop must not wait for it (Docker kills after 10 s, and the alert is lost)
    import uvicorn
    from podkop_manager import __main__
    ran = {}
    monkeypatch.setenv("PODKOP_MANAGER_PASSWORD", "secret-pass")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: ran.update(kw, app=app))
    for loop in ("_scheduler", "_pruner", "_backup_loop", "_resume"):
        monkeypatch.setattr(Hub, loop, _idle if loop != "_resume" else lambda _self: None)
    monkeypatch.setattr(Hub, "download_engine", lambda _self: None)
    assert __main__.main(["serve", "--data", str(tmp_path / "data"), "--listen", "127.0.0.1:0"]) == 0
    limit = ran.get("timeout_graceful_shutdown")
    assert limit and limit < 10
    srv = uvicorn.Server(uvicorn.Config(**{**ran, "timeout_graceful_shutdown": 1}))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.05)
    c = http.client.HTTPConnection("127.0.0.1", srv.servers[0].sockets[0].getsockname()[1], timeout=10)
    c.request("POST", "/login", "user=admin&password=secret-pass", {"Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse()
    r.read()
    c.request("GET", "/api/stream", headers={"Cookie": r.getheader("set-cookie").split(";")[0]})
    assert c.getresponse().status == 200
    srv.should_exit = True
    t.join(timeout=8)
    assert not t.is_alive()


def test_failed_backups_are_told_once_until_one_works(db, tmp_path, monkeypatch):
    key = tmp_path / "id_ed25519"
    key.write_text("x")
    db.set_setting("notify", {"webhook_url": "http://192.0.2.9/x"})
    sent, results = [], ["bad", "bad", "ok", "bad", "bad"]
    monkeypatch.setattr(notify, "send", lambda _s, message, payload, *_a: sent.append((message, payload)) or {})

    def save(*_a):
        if results.pop(0) == "bad":
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(hub_mod.backup, "save", save)
    hub, real = Hub(db, key, ROOT), asyncio.sleep

    async def wait(_s):
        await real(0.02)            # (the message is sent meanwhile)
        if not results:
            raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, "sleep", wait)

    async def go():
        with pytest.raises(asyncio.CancelledError):
            await hub._backup_loop()
    asyncio.run(go())
    assert [m for m, _ in sent] == ["podkop-manager: the daily backup failed, tried again every hour: [Errno 28] No space left on device"] * 2
    assert sent[0][1]["event"] == "backup_failed" and "backup_failed" in notify.TEXT


# --- the login limit ----------------------------------------------------------------------------------------

@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(web.asyncio, "sleep", _idle)
    monkeypatch.setattr(web, "check_password", lambda password, _stored: password == "secret-pass")


def test_a_forged_forwarded_address_does_not_get_around_the_limit(tmp_path, quick):
    c = _client(tmp_path, https=True)
    got = [_login(c, f"w{i}", headers={"X-Forwarded-For": f"192.0.2.{i}"}) for i in range(60)]
    assert got == ["/login?bad=1"] * 50 + ["/login?bad=locked"] * 10
    assert _login(c, headers={"X-Forwarded-For": "192.0.2.200"}) == "/login?bad=locked"


def test_one_user_behind_the_proxy_does_not_lock_out_the_others(tmp_path, quick):
    c = _client(tmp_path, https=True)
    a, b = ({"headers": {"X-Forwarded-For": x}} for x in ("192.0.2.1", "192.0.2.2"))
    assert [_login(c, "wrong", **a) for _ in range(30)] == ["/login?bad=1"] * 10 + ["/login?bad=locked"] * 20
    assert _login(c, **a) == "/login?bad=locked"
    # right logins do not count against the proxy, nor do they forget the wrong ones
    assert [_login(c, **b) for _ in range(60)] == ["/"] * 60
    more = [_login(c, "wrong", headers={"X-Forwarded-For": f"192.0.2.{100 + i}"}) for i in range(41)]
    assert more == ["/login?bad=1"] * 40 + ["/login?bad=locked"]


def test_without_https_the_forwarded_address_is_ignored(tmp_path, quick):
    c = _client(tmp_path)
    got = [_login(c, "wrong", headers={"X-Forwarded-For": f"192.0.2.{i}"}) for i in range(12)]
    assert got == ["/login?bad=1"] * 10 + ["/login?bad=locked"] * 2


def test_the_port_can_be_bound_to_one_address():
    assert "PODKOP_MANAGER_LISTEN: ${PODKOP_MANAGER_BIND:-0.0.0.0}:${PODKOP_MANAGER_PORT:-8080}" in (ROOT / "compose.yaml").read_text()


@pytest.mark.parametrize("listen, asked", [("0.0.0.0:8080", "127.0.0.1:8080"), ("127.0.0.1:81", "127.0.0.1:81"), ("192.0.2.5:8080", "192.0.2.5:8080")])
def test_the_health_check_asks_the_address_the_port_is_bound_to(monkeypatch, listen, asked):
    import urllib.request
    urls = []
    monkeypatch.setenv("PODKOP_MANAGER_LISTEN", listen)
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: urls.append(url))
    exec(re.search(r'CMD python -c "(.+)"', (ROOT / "Dockerfile").read_text())[1])  # noqa: S102
    assert urls == [f"http://{asked}/health"]


# --- how long logs are kept ------------------------------------------------------------------------------------

def _logs(db, days):
    for d in days:
        db.add_log(1, f"open connection to day{d}.example", "sing-box", "error")
        db.x("UPDATE logs SET t = ? WHERE id = (SELECT max(id) FROM logs)", time.time() - d * 86400)
        db.observe(1, "router", {"kind": "transport", "scope": "main-1-out", "destination": f"day{d}.example"}, {}, now=time.time() - d * 86400)


def test_keep_logs_for(tmp_path):
    c = _client(tmp_path)
    _login(c)
    db = c.db
    assert c.get("/api/manager").json()["log_days"] == 14
    for bad in (2, 0, "3", True, None):
        assert c.put("/api/manager", json={"log_days": bad}, headers=H).status_code == 400
    _logs(db, (0.5, 2, 5, 13, 15))
    left = lambda: [db.one(f"SELECT count(*) AS n FROM {t}")["n"] for t in ("logs", "observations")]

    async def pruned():
        task = asyncio.create_task(Hub(db, tmp_path / "id_ed25519", ROOT)._pruner())
        await asyncio.sleep(0.05)
        task.cancel()
    for days, n in ((14, 4), (7, 3), (3, 2), (1, 1)):
        assert c.put("/api/manager", json={"log_days": days}, headers=H).json() == {"log_days": days}
        asyncio.run(pruned())
        assert left() == [n, n]


def test_a_backup_has_no_logs_and_restores(tmp_path):
    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    _logs(db, (0.5, 2))
    db.add_event(1, "vpn_down", {})
    db.set_setting("log_days", 7)
    key = tmp_path / "id_ed25519"
    asyncssh.generate_private_key("ssh-ed25519").write_private_key(str(key))
    data = backup.make(db, key)
    assert db.one("SELECT count(*) AS n FROM logs")["n"] == 2            # only the copy is emptied
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        raw = tar.extractfile("manager.db").read()
    assert b"day0.5.example" not in raw and b"day2.example" not in raw and b"192.0.2.1" in raw
    (tmp_path / "copy.db").write_bytes(raw)
    with sqlite3.connect(tmp_path / "copy.db") as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    (tmp_path / "new").mkdir()
    new, new_key = DB(tmp_path / "new" / "m.db"), tmp_path / "new" / "id_ed25519"
    new.add_router("old", "192.0.2.7", 22, "x")
    _logs(new, (1,))
    assert backup.restore(new, new_key, data).startswith("ssh-ed25519")
    assert [r["name"] for r in new.routers()] == ["home"] and new.logs(1) == [] and new.events(1)[0]["type"] == "vpn_down"
    assert new.get_setting("log_days") == 7 and new.one("PRAGMA journal_mode")["journal_mode"] == "wal"
    _logs(new, (0.1,))                                                   # and it goes on storing them
    assert len(new.logs(1)) == 1 and new.connection_history(1)["observations"]
    assert len(DB(tmp_path / "new" / "m.db").logs(1)) == 1                # also after the next start
