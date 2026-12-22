"""The web interface in a real browser (Chromium through Playwright): every
page opens without a JavaScript error, with a router that is offline.

Needs `pip install playwright && playwright install chromium`; skipped otherwise.
"""
import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from podkop_manager.agent import AgentError
from podkop_manager.db import DB
from podkop_manager.hub import Hub
from podkop_manager.web import create_app

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]
PAGES = ["#/settings", "#/r/1", "#/r/1/usage", "#/r/1/rules", "#/r/1/global", "#/r/1/configs", "#/r/1/devices",
         "#/r/1/reliability", "#/r/1/vpn", "#/r/1/load", "#/r/1/logs", "#/r/1/history"]


class OfflineAgent:
    async def call(self, *args, **kwargs):
        raise AgentError("unreachable", "cannot connect to 192.0.2.1: test")


class TestHub(Hub):
    def _start_router(self, row):
        rt = super()._start_router(row)
        rt.agent = OfflineAgent()
        return rt


@pytest.fixture
def server(tmp_path):
    import uvicorn
    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    db.add_link_key(1, "vless://u@own.example:443#own", "own-link", 5)
    hub = TestHub(db, tmp_path / "id_ed25519", ROOT)
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(timeout=10)


def test_every_page_opens_without_script_errors(server):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001 - no browser installed here
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda m: m.type == "error" and not m.text.startswith("Failed to load resource")
                and errors.append(f"console: {m.text}"))
        page.goto(f"{server}/login")
        page.fill("#user", "admin")
        page.fill("#pw", "secret-pass")
        page.click("button[type=submit]")
        page.wait_for_url(f"{server}/**")
        page.wait_for_selector("#side a")           # the sidebar is drawn by app.js
        for hash_ in PAGES:
            page.goto(f"{server}/{hash_}")
            page.wait_for_function("document.querySelector('#main .page') !== null", timeout=10000)
            page.wait_for_timeout(300)             # the page's data loads and draws
            assert page.locator("#main").inner_text().strip(), hash_
        assert errors == [], errors
        # Keys and usage: a key's row opens to its details, the add dialog opens
        page.goto(f"{server}/#/r/1/usage")
        page.wait_for_selector("text=own-link")
        page.click("[aria-label='Show details of own-link']")
        page.wait_for_selector(".key-details")
        page.click("text=Add key")
        page.wait_for_selector("#nk-link")
        assert errors == [], errors
        # the Settings page shows this router and its agent update dialog opens
        page.goto(f"{server}/#/settings")
        page.wait_for_selector("#main >> text=home")
        # the page redraws when the router's status arrives: a plain click can find the button replaced
        page.locator("text=Update agent").first.dispatch_event("click")
        page.wait_for_selector("text=Update from this manager")
        assert errors == [], errors
        browser.close()


class OnlineAgent:
    """A router that answers: podkop runs these settings and accepts any change."""
    config = {"sections": [
        {"name": "settings", "type": "settings", "anonymous": False, "options": {}},
        {"name": "main", "type": "section", "anonymous": False, "options": {
            "connection_type": "proxy", "proxy_config_type": "url", "proxy_string": "vless://a@h:1#A",
            "user_domains": ["a.com"]}}]}

    async def call(self, name, *args, payload=None, **kwargs):
        if name == "status":
            return {"agent": {"version": "0.10.0", "capabilities": ["diagnostics", "eligibility", "heal", "resolve", "upgrade"]},
                    "podkop": {"running": False, "busy": False, "enabled": True, "paused": False, "version": "0.7.24"},
                    "fingerprint": "fp1", "singbox": {"version": "1.13", "features": []}, "router": {}, "pins": [],
                    "probe": {"state": "none"}, "heal": None,
                    # the banner on Overview and the switch on the rule's page are drawn
                    "protected": ["main"], "safe_mode": {"on": True, "since": 1, "reason": "test", "trial": True}}
        if name == "config-get":
            return {"config": self.config, "fingerprint": "fp1"}
        if name == "validate":
            return {"problems": []}
        raise AgentError("unsupported", f"{name}: not in this test")


def test_a_change_is_scheduled_from_the_apply_dialog(tmp_path):
    import copy
    import uvicorn
    from playwright.sync_api import sync_playwright

    class OnlineHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = OnlineAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    draft = copy.deepcopy(OnlineAgent.config)
    draft["sections"][1]["options"]["user_domains"] = ["a.com", "b.com"]
    db.set_draft(1, draft, "fp1")
    hub = OnlineHub(db, tmp_path / "id_ed25519", ROOT)
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules")
            page.locator("text=Review and apply").first.dispatch_event("click")
            page.wait_for_selector("text=podkop accepts these settings")
            page.click("[aria-label='When'] >> text=Later")
            page.wait_for_selector("#apply-due")
            page.screenshot(path=str(tmp_path / "schedule-dialog.png"))
            page.click(".dialog-foot >> text=Schedule")
            page.wait_for_selector("text=Scheduled for")
            v = db.scheduled(1)
            assert len(v) == 1 and v[0]["changes"] == 1 and db.draft(1) is None
            page.keyboard.press("Escape")
            page.goto(f"{base}/#/r/1/history")
            page.wait_for_selector("#h-sched")
            page.wait_for_selector("text=Apply now")
            page.screenshot(path=str(tmp_path / "schedule-history.png"), full_page=True)
            page.locator("text=Cancel").first.dispatch_event("click")
            page.click(".dialog-foot >> text=Cancel the change")     # asked first (1.64)
            page.wait_for_selector("text=cancelled")
            assert db.scheduled(1) == [] and errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_vpn_page_shows_the_tunnel_sets_its_dns_and_saves_devices(tmp_path):
    import copy
    import uvicorn
    from playwright.sync_api import sync_playwright

    calls, tests = [], []

    class VpnAgent(OnlineAgent):
        config = copy.deepcopy(OnlineAgent.config)
        config["sections"].append({"name": "vpn_1", "type": "section", "anonymous": False, "options": {
            "connection_type": "vpn", "interface": "pkvpn", "user_domain_list_type": "dynamic", "user_domains": ["corp.example"]}})
        state = {"installed": True, "configured": True, "enabled": True, "running": True, "up": True, "address": "10.9.0.2/24",
                 "remote": "vpn.example:1194", "device": "pkvpn", "username": "me", "password_set": True, "allow": {"vpn_1": ["192.168.1.5/32"]},
                 "log": ["Initialization Sequence Completed"], "dns": "10.9.0.1"}

        async def call(self, name, *args, payload=None, **kwargs):
            if name == "vpn":
                if args[0] == "test":       # the name exists only in the VPN's DNS
                    tests.append(payload)
                    return {"ok": True, "reason": "", "error": ""} if payload["dns"] == "10.9.0.1" else \
                        {"ok": False, "reason": "dns", "error": "lookup corp.example: empty result"}
                if args[0] == "set":
                    calls.append(payload)
                    self.state = dict(self.state, **{k: v for k, v in payload.items() if k in ("allow", "enabled")})
                return self.state
            return await super().call(name, *args, payload=payload, **kwargs)

    class VpnHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = VpnAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    hub = VpnHub(db, tmp_path / "id_ed25519", ROOT)
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(viewport={"width": 1280, "height": 1100})
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/vpn")
            page.wait_for_selector("text=Connected, 10.9.0.2/24")
            # the list saved per rule by 1.48.0 is shown as the tunnel's
            box = page.locator("textarea[aria-label='Devices allowed to use the VPN']")
            assert box.input_value() == "192.168.1.5/32"
            box.fill("192.168.1.5\n192.168.1.6")
            page.click("text=Save devices")
            page.wait_for_selector("text=Devices saved")
            assert calls[-1] == {"allow": {"*": ["192.168.1.5/32", "192.168.1.6/32"]}}
            # checked with the draft's settings before anything is applied: not found, but the VPN's DNS knows it
            page.wait_for_selector("text=corp.example: the name is not found by podkop's DNS")
            page.wait_for_selector("text=It opens when the name is resolved by the VPN's DNS server, 10.9.0.1")
            page.click("text=Use it for the VPN rules")
            page.wait_for_selector("text=The VPN rules resolve their names through it")
            page.wait_for_selector("text=corp.example opens through the VPN")
            assert {"host": "corp.example", "dns": ""} in tests and {"host": "corp.example", "dns": "10.9.0.1"} in tests
            page.goto(f"{base}/#/r/1/rules/vpn_1")
            page.wait_for_selector("text=Review and apply")           # the DNS went into the draft
            assert not errors, errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


class DevicesAgent(OnlineAgent):
    """agent 0.28: the device list and "where does it go"."""
    async def call(self, name, *args, payload=None, **kwargs):
        if name == "status":
            st = await super().call(name)
            st["agent"]["capabilities"] += ["devices", "route"]
            st["protected"], st["safe_mode"] = [], {"on": False}
            return st
        if name == "devices":
            return {"devices": [{"ip": "192.168.1.20", "mac": "aa:bb:cc:00:00:20", "name": "tv", "fixed": False, "lease": True}]}
        if name == "route":
            return {"target": payload["target"], "kind": "domain", "from": "", "final": "direct-out", "unread": [], "nft_set": None,
                    "seen": None, "dns": {"address": "198.18.0.5", "fakeip": True},
                    "match": {"rule": 3, "outbound": "main-out", "list": "main-user-domains-ruleset", "every": False}}
        return await super().call(name, *args, payload=payload, **kwargs)


def test_devices_page_and_where_does_it_go(tmp_path):
    import uvicorn
    from playwright.sync_api import sync_playwright

    class DevicesHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = DevicesAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    hub = DevicesHub(db, tmp_path / "id_ed25519", ROOT)
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/devices")
            page.wait_for_selector("text=tv")
            page.select_option("[aria-label='Traffic of tv']", "main")
            page.wait_for_selector("text=address from DHCP, it may change")
            page.screenshot(path=str(tmp_path / "devices.png"), full_page=True)
            page.goto(f"{base}/#/r/1/rules")          # at once: the draft is saved half a second later
            page.wait_for_selector("text=Where does it go?")
            for _ in range(40):
                d = db.draft(1)
                if d and d["config"]["sections"][1]["options"].get("fully_routed_ips"):
                    break
                time.sleep(0.1)
            assert db.draft(1)["config"]["sections"][1]["options"]["fully_routed_ips"] == ["192.168.1.20"]
            page.click("text=Where does it go?")
            page.fill("[aria-label='Name or address']", "a.com")
            page.click("text=Ask the router")
            page.wait_for_selector("text=Rule main takes it (its own domains).")
            page.screenshot(path=str(tmp_path / "route.png"))
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_rule_servers_show_flags_and_sort_by_ping(tmp_path):
    import copy
    import uvicorn
    from playwright.sync_api import sync_playwright
    from test_podkop import ROWS

    class AutoAgent(OnlineAgent):
        config = copy.deepcopy(OnlineAgent.config)
        config["sections"][1]["options"] = {"connection_type": "proxy", "proxy_config_type": "urltest",
                                            "urltest_proxy_links": ["vless://a@h:1#A"]}

        async def call(self, name, *args, payload=None, **kwargs):
            if name == "status":
                st = await super().call(name)
                st["protected"], st["safe_mode"] = [], {"on": False}
                return st
            return await super().call(name, *args, payload=payload, **kwargs)

    class AutoHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = AutoAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    from podkop_manager import podkop
    db.set_auto_rule(1, "main", podkop.check_auto_rule({"countries": ["PL"], "top": 2, "fallback": 1}))
    db.finish_probe_run(db.add_probe_run(1, "manual"), "done", {"finished": "2026-10-17T21:00:00Z", "rows": ROWS})
    app = create_app(db, AutoHub(db, tmp_path / "id_ed25519", ROOT), "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(viewport={"width": 1500, "height": 1400})
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules/main")
            page.click("details[data-panel=probe] > summary")          # closed at first: its summary shows the filter
            page.wait_for_selector("text=Matches now: 3 servers")
            rows = lambda: page.locator(".servers table tr td:first-child").all_inner_texts()      # noqa: E731
            picked = rows()
            assert "\U0001F1F5\U0001F1F1 PL" in page.locator(".servers table").inner_text()      # the flag of Poland
            page.click(".servers table th button")
            medians = [float(x.split()[0]) for x in page.locator(".servers table tr td:nth-child(5)").all_inner_texts()]
            assert medians == sorted(medians) and sorted(rows()) == sorted(picked)
            page.locator(".servers").screenshot(path=str(tmp_path / "servers.png"))
            page.click(".servers table th button")
            assert rows() == picked and errors == [], errors
            # the nightly probe is not on a rule's page: it has its card at the bottom of Keys and usage
            assert page.locator("#probe-sched, [id^=sched-]").count() == 0
            assert page.locator("a:has-text('Keys and usage')").count() >= 1
            page.goto(f"{base}/#/r/1/usage")
            page.wait_for_selector("#nightly-probe h2:has-text('Nightly probe')")
            page.wait_for_selector("#probe-sched")
            page.fill("#probe-sched", "03:30")
            page.locator("#probe-sched").dispatch_event("change")
            page.wait_for_selector("#nightly-probe :text('Every day at 03:30')")
            assert db.probe_settings(1)["schedule"] == "03:30"
            page.fill("#probe-sched2", "19:00")
            page.locator("#probe-sched2").dispatch_event("change")
            page.wait_for_selector("#nightly-probe :text('Every day at 03:30 and 19:00')")
            assert db.probe_settings(1)["schedule2"] == "19:00"
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def _serve(hub, db):
    import uvicorn
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return srv, t, f"http://127.0.0.1:{port}"


def test_a_reverted_apply_says_so_and_keeps_the_draft(tmp_path):
    # 1.59: the dialog kept "podkop accepts these settings" above the red result, a disabled
    # "Applying failed" button, and nothing outside it said the change was undone
    import copy
    from playwright.sync_api import sync_playwright

    class Reverting(OnlineAgent):
        async def call(self, name, *args, payload=None, **kwargs):
            if name == "apply":
                return {"job": "1-1"}
            if name == "job":
                await asyncio.sleep(0.3)
                return {"state": "reverted", "message": "podkop did not come up; the old settings are back",
                        "reason": "sing-box: unknown transport"}
            return await super().call(name, *args, payload=payload, **kwargs)

    class RevHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = Reverting()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    draft = copy.deepcopy(OnlineAgent.config)
    draft["sections"][1]["options"]["user_domains"] = ["a.com", "b.com"]
    db.set_draft(1, draft, "fp1")
    srv, t, base = _serve(RevHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules")
            page.locator("text=Review and apply").first.dispatch_event("click")
            page.wait_for_selector("text=podkop accepts these settings")
            assert page.locator(".dialog-foot >> text=Cancel").count() == 1
            page.click(".dialog-foot >> text=Apply")
            page.wait_for_selector("text=did not stay on the router")
            assert page.locator("text=podkop accepts these settings").count() == 0
            page.wait_for_selector(".dialog-foot >> button:has-text('Back to the draft'):not([disabled])")
            page.screenshot(path=str(tmp_path / "reverted-dialog.png"))
            page.click(".dialog-foot >> text=Back to the draft")
            page.wait_for_selector("[aria-label='Last apply'] >> text=unknown transport")
            assert db.draft(1) is not None
            page.click("[aria-label='Last apply'] >> text=Dismiss")
            page.wait_for_selector("[aria-label='Last apply']", state="detached")
            assert db.get_setting("last_undone:1") is None and errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_the_bell_watches_a_server_and_settings_lists_it(tmp_path):
    from playwright.sync_api import sync_playwright
    link = "vless://u@de1.example:443?type=tcp#DE-1"

    class Watching(OnlineAgent):
        config = {"sections": [
            {"name": "settings", "type": "settings", "anonymous": False, "options": {}},
            {"name": "main", "type": "section", "anonymous": False, "options": {
                "connection_type": "proxy", "proxy_config_type": "selector", "selector_proxy_links": [link]}}]}
        watched = []

        async def call(self, name, *args, payload=None, **kwargs):
            if name == "status":
                st = await super().call(name, *args, payload=payload, **kwargs)
                st["agent"]["capabilities"] = st["agent"]["capabilities"] + ["server-watch"]
                st["watched"] = self.watched
                st.pop("safe_mode")
                return st
            if name == "server-watch":
                if args[0] == "set":
                    type(self).watched = [dict(x, state="up", since=0) for x in payload["servers"]]
                return self.watched
            return await super().call(name, *args, payload=payload, **kwargs)

    class WHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = Watching()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    srv, t, base = _serve(WHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules/main")
            page.wait_for_selector("[aria-label^='Watch DE-1']")
            page.click("[aria-label^='Watch DE-1']")
            page.wait_for_selector("[aria-label='Stop watching DE-1']")
            assert Watching.watched and Watching.watched[0]["section"] == "main" and Watching.watched[0]["name"] == "DE-1"
            assert db.draft(1) is None                     # watching is no change of the settings
            page.goto(f"{base}/#/settings")
            page.wait_for_selector("text=home · main")
            page.click("text=Which events send a message")
            page.wait_for_selector("text=server down")
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_on_a_phone_the_menu_folds_and_the_page_starts_at_the_top(tmp_path):
    from playwright.sync_api import sync_playwright

    class PhoneHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = OnlineAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    srv, t, base = _serve(PhoneHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector(".menu-btn")
            page.goto(f"{base}/#/r/1")
            page.wait_for_selector("#main h1")
            assert page.locator("#side-nav").is_hidden()
            assert page.locator("#main h1").bounding_box()["y"] < 300          # was ~640 under the whole menu
            page.screenshot(path=str(tmp_path / "phone-overview.png"))
            page.click(".menu-btn")
            page.wait_for_selector("#side-nav >> text=History")
            page.click("#side-nav >> text=History")
            page.wait_for_selector("#side-nav", state="hidden")
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_a_switch_turned_on_and_off_again_is_no_change(tmp_path):
    # 1.62: "Disable QUIC" on and off left disable_quic "0" in the draft: "1 change not applied"
    from playwright.sync_api import sync_playwright

    class OnlineHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = OnlineAgent()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    srv, t, base = _serve(OnlineHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/global")
            box = page.locator("[data-k='disable_quic']")
            box.check()
            page.wait_for_selector("text=1 change not applied")      # the draft bar, as on Rules (1.64)
            page.locator("[data-k='disable_quic']").uncheck()
            page.wait_for_selector("[aria-label='Unapplied changes']", state="detached")
            page.wait_for_timeout(1200)           # the draft's save (500 ms later) went out
            assert db.draft(1) is None and errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_a_rule_is_green_only_while_its_sites_answer(tmp_path):
    # 1.66.0: the router opens each rule's sites the way a LAN device does; the dot follows them
    from playwright.sync_api import sync_playwright

    class SiteAgent(OnlineAgent):
        answer = {"ip": "198.18.0.4", "exit": 0, "code": 200, "seconds": 0.3}
        switched = [{"section": "main", "server": "main-1-out", "until": 4102444800, "from": "main-3-out", "site": "a.com"}]

        async def call(self, name, *args, payload=None, **kwargs):
            if name == "status":
                st = await super().call(name)
                st["agent"]["capabilities"] = st["agent"]["capabilities"] + ["site-check"]
                st["podkop"]["running"], st["protected"], st["safe_mode"] = True, [], {"on": False}
                st["proxies"] = {"groups": [{"name": "main-out", "now": "main-1-out", "all": ["main-1-out"]}]}
                st["switched"] = self.switched
                return st
            if name == "site-check":
                return {d: self.answer for d in payload["domains"]}
            if name == "server-switch":
                self.switched = []
                return {"section": args[0], "switched": True, "to": "auto"}
            return await super().call(name, *args, payload=payload, **kwargs)

    agent = SiteAgent()

    class SiteHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = agent
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    hub = SiteHub(db, tmp_path / "id_ed25519", ROOT)
    srv, t, base = _serve(hub, db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(viewport={"width": 1400, "height": 1200})
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules")
            page.wait_for_selector(".dot.ok[title^='working: a.com; switched from main-3-out to main-1-out until']", timeout=30000)
            # Overview: the rule is on another server for a while; back to automatic in one click
            page.goto(f"{base}/#/r/1")
            page.wait_for_selector(".mode:has-text('switched')")
            page.click("button:has-text('Back to automatic')")
            page.wait_for_selector("text=main: back to automatic")
            page.goto(f"{base}/#/r/1/rules")
            page.wait_for_selector(".dot.ok[title='working: a.com']", timeout=30000)
            # the site stops answering: red at the next check (Save wakes it at once)
            agent.answer = {"ip": "198.18.0.4", "exit": 28, "code": 0, "seconds": 10}
            page.goto(f"{base}/#/r/1/reliability")
            page.click("text=Protection and settings")
            card = page.locator("section[aria-label='Site checks']")
            card.wait_for()
            assert card.locator("input[aria-label='Sites of main']").get_attribute("placeholder") == "a.com"
            card.locator("input[aria-label='Sites of main']").fill("www.a.com")
            card.locator("button:has-text('Save')").click()
            page.wait_for_selector("text=Site checks saved")
            card.screenshot(path=str(tmp_path / "card.png"))
            assert db.get_setting("site_checks:1")["domains"] == {"main": ["www.a.com"]}
            page.goto(f"{base}/#/r/1/rules")
            page.wait_for_selector(".dot.bad[title='www.a.com: no answer in 10 s']", timeout=30000)
            page.screenshot(path=str(tmp_path / "rules.png"))
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_hold_switch_overlap_warnings_switch_counts_and_collapsed_log_lines(tmp_path):
    """1.67: a rule's "Keep the server while it works" switch, its warnings
    about repeated and misplaced domains, the switches card, and repeated log
    lines shown once with ×N."""
    from playwright.sync_api import sync_playwright

    class Holding(OnlineAgent):
        config = {"sections": [
            {"name": "settings", "type": "settings", "anonymous": False, "options": {}},
            {"name": "ai", "type": "section", "anonymous": False, "options": {
                "connection_type": "proxy", "proxy_config_type": "urltest", "urltest_proxy_links": ["vless://u@a.example:443#A"],
                "user_domain_list_type": "text", "user_domains_text": "stripe.com\nclaude.ai"}},
            {"name": "main", "type": "section", "anonymous": False, "options": {
                "connection_type": "proxy", "proxy_config_type": "urltest", "urltest_proxy_links": ["vless://u@b.example:443#B"],
                "user_domain_list_type": "text", "user_domains_text": "js.stripe.com\nwandb.ai\nwandb.ai",
                "user_subnet_list_type": "dynamic", "user_subnets": ["perplexity.ai", "10.0.0.0/8"]}}]}
        held = []

        async def call(self, name, *args, payload=None, **kwargs):
            if name == "status":
                st = await super().call(name, *args, payload=payload, **kwargs)
                st["agent"]["capabilities"] = st["agent"]["capabilities"] + ["server-switch", "server-hold"]
                st["switched"] = [{"section": s, "server": f"{s}-1-out", "hold": True} for s in self.held]
                st.pop("safe_mode")
                return st
            if name == "server-switch":
                if args[1:] == ("hold",):
                    type(self).held = [*self.held, args[0]]
                return {"section": args[0], "held": True, "to": f"{args[0]}-1-out"}
            return await super().call(name, *args, payload=payload, **kwargs)

    class HHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = Holding()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    db.add_switch(1, "main", "main-1-out", "main-2-out", "urltest")
    line = "Tue Dec  8 15:18:0{} 2026 daemon.err sing-box[1]: ERROR[0000] [{} 5.0s] connection: open connection to x.example:443 using outbound/direct[direct-out]: lookup x.example: empty result"
    for i in range(5):
        db.add_log(1, line.format(i, 100 + i), "sing-box", "error")
    db.add_log(1, "Tue Dec  8 15:19:00 2026 daemon.info podkop-agent: other", "agent", "info")
    srv, t, base = _serve(HHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules/main")
            page.wait_for_selector("text=Listed twice: wandb.ai.")
            page.wait_for_selector("text=js.stripe.com is already caught by rule 1 (ai)")
            page.wait_for_selector("text=Your subnets has a name (perplexity.ai)")
            page.click("text=Keep the server while it works")
            page.wait_for_selector("text=main keeps its server while it works")
            assert db.get_setting("hold:1") == ["main"] and Holding.held == ["main"]
            assert db.draft(1) is None                     # saved at once, not a change of the settings
            page.goto(f"{base}/#/r/1/reliability")
            page.wait_for_selector("text=Server switches")
            assert "Kept while it works" in page.locator("[aria-label='Server switches']").inner_text()
            page.goto(f"{base}/#/r/1/logs")
            page.wait_for_selector("text=×5")
            assert page.locator(".logline").count() == 2
            page.click("button:has-text('More')")
            with page.expect_download() as d:
                page.click("a:has-text('Download')")
            assert Path(d.value.path()).read_text().count("\n") == 7      # six lines after the header
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def test_router_load_page_draws_its_charts(tmp_path):
    import math
    import os
    import uvicorn
    from playwright.sync_api import sync_playwright

    class LoadAgent(OnlineAgent):
        async def call(self, name, *args, payload=None, **kwargs):
            if name == "load":
                raise AgentError("busy", "not in this test")
            r = await super().call(name, *args, payload=payload, **kwargs)
            if name == "status":
                r["agent"]["capabilities"].append("load")
                r["safe_mode"] = None
            return r

    class LoadHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = LoadAgent()
            rt.load_last = {"model": "Test router", "cpu": [[0]] * 5}
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    now = time.time()
    for i in range(1440):
        busy = 12 + 8 * math.sin(i / 90) + (70 if i % 400 in (200, 201, 202) else 0)
        if 600 < i < 660:
            continue                # the router was away: the lines break
        db.add_load(1, now - 60 * (1439 - i), {
            "seconds": 60, "cpu": busy, "core": min(100, busy * 1.6), "softirq": busy / 4, "singbox_cpu": busy / 2, "load1": busy / 25,
            "mem_total": 488, "mem_used": 210 + i / 40, "singbox_mem": 70 + i / 60, "wan_down": busy * 3, "wan_up": busy / 2, "vpn_down": None,
            "vpn_up": None, "connections": int(300 + busy * 5), "temp": 55 + busy / 10, "flash_free": 48.5, "tmp_used": 9,
            "top": json.dumps([["sing-box", round(busy / 2, 1)], ["ksoftirqd/0", 2.1], ["<b>odd</b>", 1]])})
    hub = LoadHub(db, tmp_path / "id_ed25519", ROOT)
    app = create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    base, shots = f"http://127.0.0.1:{port}", Path(os.environ.get("SHOTS") or tmp_path)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/load")
            page.wait_for_selector(".lchart svg")
            assert page.locator(".load-grid > section").count() == 6        # no VPN here: no chart for it
            assert page.locator("td >> text=<b>odd</b>").count() == 1       # program names are text, not HTML
            page.locator(".lchart svg").first.hover()
            assert "all cores" in page.locator(".lchart .tip").first.inner_text()
            page.screenshot(path=str(shots / "load-light.png"), full_page=True)
            page.click("[aria-label='Time range'] >> text=1 h")
            page.wait_for_function("document.querySelector(\".seg button[aria-pressed=true]\").textContent === '1 h'")
            page.click("summary >> text=Numbers")
            page.wait_for_selector("details table tbody tr")
            hub.publish({"type": "load", "router_id": 1})                   # a new sample: the open table stays
            page.wait_for_timeout(500)
            assert page.locator("details[open] table").count() == 1
            page.select_option("#load-every", "10")
            page.wait_for_selector("text=Load recording saved")
            assert db.get_setting("load:1") == {"interval": 10}
            page.emulate_media(color_scheme="dark")
            page.goto(f"{base}/#/r/1")
            page.goto(f"{base}/#/r/1/load")
            page.wait_for_selector(".lchart svg")
            page.wait_for_timeout(600)
            page.screenshot(path=str(shots / "load-dark.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 800})
            page.wait_for_timeout(300)
            wide = page.evaluate("""[...document.querySelectorAll('#main *')].filter((e) => e.getBoundingClientRect().right > innerWidth + 1)
                .map((e) => `${e.tagName}.${e.className.baseVal ?? e.className} ${Math.round(e.getBoundingClientRect().right)}`)""")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), wide[:8]
            page.screenshot(path=str(shots / "load-phone.png"), full_page=True)
            assert errors == [], errors
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)
