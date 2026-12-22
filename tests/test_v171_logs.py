"""1.71.0, Logs: which names got no DNS answer, no failures made of normal lines,
routine lines hidden, one clock for the page, a header in the downloaded log."""
import datetime as dt
import time

import pytest

from podkop_manager import __version__, podkop, reliability

SB = "Tue Dec 22 15:23:14 2026 daemon.err sing-box[1]: "
VPN = "Tue Dec 22 15:23:14 2026 daemon.{} podkop-vpn[1]: "
ONE = SB + "ERROR[0000] [1 5.0s] dns: server dns-server: exchange failed for {}. IN A: context deadline exceeded"
MORE = SB + "ERROR[0000] dns: server dns-server: {} more exchanges failed in 10s, the last for {}. IN A: context deadline exceeded"
PAUSED = SB + ("WARN[0000] [1 5.0s] dns: provider DNS does not answer for server dns-server "
               "(context deadline exceeded), no fallback for it for 1m0s")
DOWN = SB + ("WARN[0000] dns: server dns-server failed 2 times in a row (timeout), "
             "answering from provider DNS 192.0.2.53 until it is back")
DOWN_0901 = SB + "WARN[0000] dns: server dns-server failed 2 times in a row: queries to it fail at once"


# --- the summary (dns-logs-1) --------------------------------------------------------------------

def test_the_summary_names_what_got_no_dns_answer():
    lines = [ONE.format("a.example.com"), MORE.format(15, "a.example.com"), ONE.format("b.example.com"), PAUSED, PAUSED]
    s = reliability.log_summary([{"t": 1000, "line": x} for x in lines], {}, {})
    assert s["dns_names"] == {"a.example.com": 16, "b.example.com": 1}
    assert s["dns_outages"] == 0 and s["dns_provider_silent"] == 2       # the fallback paused, not two lookups
    assert s["servers"] == [] and s["worst_hour"] is None


def test_the_summary_counts_a_dns_server_that_failed_itself():
    s = reliability.log_summary([{"t": 1000, "line": x} for x in (DOWN, DOWN_0901)], {}, {})
    assert s["dns_outages"] == 2 and s["dns_names"] == {} and s["dns_provider_silent"] == 0


# --- Connection health (dns-logs-2) --------------------------------------------------------------

def _observations(tmp_path, monkeypatch, lines):
    from test_schedule import _hub
    db, hub, rt, rid = _hub(tmp_path)
    seen = []
    monkeypatch.setattr(hub, "observe", lambda r, source, o: seen.append(o))
    for line in lines:
        hub._on_message(rt, {"type": "log", "line": line})
    assert len(db.logs(rid)) == len(lines)           # stored all the same
    return seen


def test_normal_lines_are_no_failures(tmp_path, monkeypatch):
    assert _observations(tmp_path, monkeypatch, [
        VPN.format("info") + "TLS: Initial packet from [AF_INET]192.0.2.7:1194, sid=1234abcd 5678abcd",
        VPN.format("info") + "TLS: move_session: dest=TM_ACTIVE src=TM_INITIAL reinit_src=1",
        VPN.format("info") + "TLS: tls_multi_process: initial untrusted session promoted to trusted",
        SB + "WARN[0000] dns: server dns-server falls back to provider DNS when it fails",
        SB + "WARN[0000] dns: no provider DNS fallback for server vpn_1-domain-resolver: bind_interface pkvpn of outbound vpn_1-out",
        SB + "WARN[0000] dns: provider DNS for the fallback on wan (wan): 192.0.2.53, 192.0.2.54",
        SB + "WARN[0000] dns: provider DNS on wan (wan): 192.0.2.53, 192.0.2.54",
        SB + "WARN[0000] dns: provider DNS, each through its uplink: wan (wan): 192.0.2.53",
        SB + "WARN[0000] dns: server dns-server answers again, provider DNS no longer used",
        "Tue Dec 22 13:13:05 2026 user.notice podkop: [info] GitHub is unavailable [1/10] (max-timeout=5)",
    ]) == []


def test_failures_and_switches_are_still_observed(tmp_path, monkeypatch):
    seen = _observations(tmp_path, monkeypatch, [
        VPN.format("err") + "TLS Error: TLS key negotiation failed to occur within 60 seconds (check your network connectivity)",
        VPN.format("notice") + "[server] Inactivity timeout (--ping-restart), restarting",       # OpenVPN logs it at info
        ONE.format("a.example.com"), PAUSED, DOWN,
        SB + "ERROR[0000] [2 5.0s] connection: open connection to x.example:443 using outbound/vless[main-4-out]: i/o timeout",
        SB + "WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-1-out to main-2-out",
    ])
    assert [(o["kind"], o["scope"]) for o in seen] == [("transport", "unattributed"), ("transport", "unattributed"),
                                                      *[("dns", "unattributed")] * 3,
                                                      ("transport", "main-4-out"), ("switch", "main-urltest-out")]


# --- unimportant lines (dns-logs-3, dns-logs-4) --------------------------------------------------

ROUTINE = [
    VPN.format("err") + "event_wait : Interrupted system call (fd=-1,code=4)",
    VPN.format("warn") + "Attempting to send data packet while data channel offload is in use. Dropping packet",
    VPN.format("warn") + "WARNING: this configuration may cache passwords in memory -- use the auth-nocache option to prevent this",
    VPN.format("info") + "Pushed option removed by filter: 'route 192.0.2.0 255.255.255.0'",
    VPN.format("info") + "VERIFY OK: depth=1, CN=example-ca",
    VPN.format("info") + "VERIFY KU OK",
    VPN.format("info") + "VERIFY EKU OK",
    VPN.format("info") + "Validating certificate extended key usage",
    VPN.format("info") + "++ Certificate has EKU (str) TLS Web Server Authentication, expects TLS Web Server Authentication",
    VPN.format("info") + "net_iface_new: add pkvpn type ovpn",
    VPN.format("info") + "net_iface_mtu_set: mtu 1500 for pkvpn",
    VPN.format("info") + "net_iface_up: set pkvpn up",
    VPN.format("info") + "net_addr_v4_add: 192.0.2.10/24 dev pkvpn",
    VPN.format("info") + "net_addr_v4_del: 192.0.2.10 dev pkvpn",
    VPN.format("info") + "net_iface_del: delete pkvpn",
    "Tue Dec 22 13:13:00 2026 cron.err crond[1]: USER root pid  1780 cmd /usr/bin/podkop list_update",
    "Tue Dec 22 13:13:00 2026 user.notice podkop: [info] ✅ DNS check passed",
    "Tue Dec 22 13:13:01 2026 user.notice podkop: [info] ✅ GitHub connection check passed",
    "Tue Dec 22 13:13:01 2026 user.notice podkop: [info] ✅ GitHub connection check passed (via proxy)",
    "Tue Dec 22 13:13:01 2026 user.notice podkop: [info] 📥 Downloading and processing lists...",
    "Tue Dec 22 13:13:01 2026 user.notice podkop: [info] Importing community subnet lists for 'telegram' section",
    "Tue Dec 22 13:13:02 2026 user.notice podkop: [debug] Adding 81 elements to nft set podkop_subnets",
    "Tue Dec 22 13:13:03 2026 user.notice podkop-agent: strict guard: 127 domains, 0 subnets, 58 resolved addresses",
]
VISIBLE = [
    # failures that share words with the routine texts
    (VPN.format("err") + "event_wait : Bad file descriptor (fd=-1,code=9)", "error"),
    (VPN.format("err") + "read UDPv4 [EINTR]: Interrupted system call (fd=6,code=4)", "error"),
    (VPN.format("warn") + "WARNING: No server certificate verification method has been enabled.", "warn"),
    (VPN.format("err") + "VERIFY ERROR: depth=0, error=certificate has expired: CN=server", "error"),
    (VPN.format("info") + "VERIFY EKU ERROR", "info"),
    (VPN.format("info") + "VERIFY KU ERROR", "info"),
    (VPN.format("info") + "++ Certificate has EKU (str) TLS Web Client Authentication, expects TLS Web Server Authentication", "info"),
    (VPN.format("warn") + "net_iface_new: netlink command failed: Not supported", "warn"),
    (VPN.format("warn") + "net_addr_v4_add: 192.0.2.10/24 dev pkvpn: failed", "warn"),
    (VPN.format("info") + "AUTH: Received control message: AUTH_FAILED", "info"),
    # start, connect and stop of the VPN
    (VPN.format("info") + "Initialization Sequence Completed", "info"),
    (VPN.format("info") + "SIGTERM received, sending exit notification to peer", "info"),
    (VPN.format("info") + "SIGTERM[hard,] received, process exiting", "info"),
    # the list update: start, end, failures
    ("Tue Dec 22 13:13:00 2026 user.notice podkop: [info] 🔄 Starting lists update...", "info"),
    ("Tue Dec 22 13:13:20 2026 user.notice podkop: [info] ✅ Lists update completed successfully", "info"),
    ("Tue Dec 22 13:13:20 2026 user.notice podkop: [error] ❌ Lists update failed", "error"),
    ("Tue Dec 22 13:13:00 2026 user.notice podkop: [info] DNS is unavailable [1/60]", "info"),
    ("Tue Dec 22 13:13:01 2026 user.notice podkop: [info] GitHub is unavailable [1/10] (max-timeout=5)", "info"),
    ("Tue Dec 22 13:13:01 2026 user.notice podkop: [error] Importing community subnet lists for 'telegram' section failed", "error"),
    ("Tue Dec 22 13:13:00 2026 cron.err crond[1]: USER root pid 1781 cmd /usr/bin/podkop restart", "info"),
    ("Tue Dec 22 13:13:00 2026 cron.err crond[1]: can't open crontab", "error"),
    ("Tue Dec 22 13:13:03 2026 user.notice podkop-agent: strict guard: nft refused the table", "info"),
    ("Tue Dec 22 13:13:03 2026 user.notice podkop-agent: strict guard: the firewall table was gone or changed; put back", "info"),
    # the same words from another program are not routine
    ("Tue Dec 22 13:13:03 2026 user.notice podkop-agent: VERIFY KU OK", "info"),
]


@pytest.mark.parametrize("line", ROUTINE)
def test_routine_lines_are_unimportant(line):
    assert podkop.parse_log(line)["level"] == "noise"


@pytest.mark.parametrize("line,level", VISIBLE)
def test_failures_starts_and_ends_stay_visible(line, level):
    assert podkop.parse_log(line)["level"] == level


# --- the downloaded log (company-1) --------------------------------------------------------------

def test_the_downloaded_log_says_which_router_it_is(tmp_path, monkeypatch):
    from test_web import FakeHub, FakeRouter, client
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        c.db.add_log(1, "Tue Dec 22 13:13:03 2026 user.notice podkop-agent: other", "agent", "info")
        row = c.db.router(1)
        first, line = c.get("/api/routers/1/logs.txt").text.splitlines()
        assert first == (f"# router {row['name']} ({row['host']}:{row['port']}), manager {__version__}, agent unknown, "
                         f"router UTC offset unknown, this server's UTC offset {time.strftime('%z')}")
        assert line.endswith("podkop-agent: other")
        rt = FakeRouter()
        rt.status = {"agent": {"version": "0.40.0"}, "router": {"utc_offset": "+0500"}}
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        first = c.get("/api/routers/1/logs.txt").text.splitlines()[0]
        assert ", agent 0.40.0, router UTC offset +0500, " in first


# --- the page: one clock, servers in one row, the first 5000 lines, the DNS text -------------------

def test_logs_page(tmp_path):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright
    from test_browser import DB, ROOT, TestHub, _serve

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")

    def add(t, line):
        p = podkop.parse_log(line)
        db.x("INSERT INTO logs (router_id, t, line, source, level) VALUES (1, ?, ?, ?, ?)", t.timestamp(), line, p["source"], p["level"])
    utc = dt.timezone.utc
    # two days back, the router at UTC+5, the browser at UTC+4: 19:00 UTC is the router's midnight
    day = dt.datetime.now(utc).replace(hour=19, minute=0, second=0, microsecond=0) - dt.timedelta(days=2)
    agent = "{:%a %b %d %H:%M:%S %Y} user.notice podkop-agent: {}"
    five = dt.timezone(dt.timedelta(hours=5))
    for secs, text in ((-10, "before"), (10, "after")):
        t = day + dt.timedelta(seconds=secs)
        add(t, agent.format(t.astimezone(five), text))
    t = day + dt.timedelta(minutes=1)
    add(t, agent.format(t.astimezone(dt.timezone(dt.timedelta(hours=4))), "same clock"))
    err = SB + "ERROR[0000] [{} 5.0s] connection: open connection to x.example:{} using outbound/vless[{}]: i/o timeout"
    for i, (port, tag) in enumerate(((80, "main-1-out"), (5222, "main-2-out"), (5222, "main-2-out"), (443, "main-2-out"))):
        add(t + dt.timedelta(seconds=i + 1), err.format(100 + i, port, tag))
    now = dt.datetime.now(utc)
    for i, line in enumerate((ONE.format("a.example.com"), MORE.format(4, "b.example.com"), PAUSED)):
        add(now + dt.timedelta(seconds=i - 60), line)
    srv, th, base = _serve(TestHub(db, tmp_path / "id_ed25519", ROOT), db)
    live = "async (m) => (await import('/static/state.js')).S.view.onLog(m)"
    msg = {"router_id": 1, "t": time.time(), "line": "live", "msg": "live line", "source": "agent", "level": "info", "time": "00:00:00"}
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(timezone_id="Asia/Yerevan", locale="en-US")
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/logs")
            page.wait_for_selector(".logline")
            # one clock: the browser's, date and time; the router's own when it differs
            cell = [page.locator(".logline", has_text=x).locator("span").first for x in ("before", "after", "same clock")]
            local = day.astimezone(dt.timezone(dt.timedelta(hours=4)))
            assert [c.inner_text() for c in cell] == [f"{local:%b} {local.day} {x}" for x in ("22:59:50", "23:00:10", "23:01:00")]
            assert [c.get_attribute("title") for c in cell] == ["the router's clock: 23:59:50", "the router's clock: 00:00:10", None]
            # errors of two servers, or of two ports, are not one row
            rows = page.locator(".logline.error", has_text="x.example")
            assert rows.count() == 3 and "×2" in rows.nth(1).inner_text() and "main-1-out" in rows.nth(0).inner_text()
            # the summary's DNS part
            page.wait_for_selector("text=no DNS answer for 2 names (b.example.com, a.example.com)")
            assert "DNS server itself" not in page.locator("details.card > summary").inner_text()
            # an engine that does not log the names yet: the pauses of its fallback are all there is
            with db.lock:
                db.conn.execute("DELETE FROM logs WHERE line LIKE '%exchange%failed%'")
            page.reload()
            page.wait_for_selector("text=the DNS server and the provider's DNS both did not answer 1 times")
            page.wait_for_selector(".logline")
            # a live line is added below, also with a start time ...
            page.evaluate(live, msg)
            page.wait_for_selector("text=live line")
            page.fill("#log-from", f"{local - dt.timedelta(hours=1):%Y-%m-%dT%H:%M}")
            page.dispatch_event("#log-from", "change")
            page.wait_for_selector("text=the first 5000 at most")
            page.wait_for_function("!document.querySelector('.loglines').innerText.includes('live line')")
            page.evaluate(live, msg)
            page.wait_for_selector("text=live line")
            # ... but not below the first 5000 lines of many more
            old = (day - dt.timedelta(minutes=30)).timestamp()
            with db.lock:
                db.conn.executemany("INSERT INTO logs (router_id, t, line, source, level) VALUES (1, ?, ?, 'agent', 'info')",
                                    [(old + i / 100, f"filler {i}") for i in range(5000)])
            page.fill("#log-from", f"{local - dt.timedelta(minutes=50):%Y-%m-%dT%H:%M}")
            page.dispatch_event("#log-from", "change")
            page.wait_for_function("document.querySelector('.loglines').innerText.includes('filler')", timeout=60000)
            page.evaluate(live, msg)
            assert "live line" not in page.locator(".loglines").inner_text()
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=10)
