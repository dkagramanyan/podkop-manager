"""1.67.0 (agent 0.36.0, manager 0.54.0): fewer server switches. A rule can be
held on its server while its sites open; servers whose real connections fail
in bursts are kept out of the nightly pick and of moves; switches are counted
per rule; the Logs page takes a time range, collapses repeats and downloads."""
import asyncio
import json
import time

from podkop_manager import podkop, reliability, sites
from test_sites import _switch, _switch_hub

# --- agent: hold, a lease of 0, servers to avoid ---------------------------------------------


def test_agent_holds_a_rule_on_the_server_urltest_uses_now(tmp_path):
    r = _switch(tmp_path, "cmd_server_switch main hold", json.dumps({"url": "https://chatgpt.com/"}))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"section": "main", "switched": False, "held": True, "to": "main-3-out"}
    assert (tmp_path / "selected").read_text().splitlines() == ["main main-3-out"]
    assert (tmp_path / "run/swap").read_text() == "main\tmain-3-out\t0\tmain-3-out\tchatgpt.com\n"
    assert not (tmp_path / "events").exists()           # nothing moved
    out = json.loads(_switch(tmp_path, "swaps_json").stdout)
    assert out == [{"section": "main", "server": "main-3-out", "until": 0, "from": "main-3-out", "site": "chatgpt.com", "hold": True}]
    # again: held already, nothing selected
    r = _switch(tmp_path, "cmd_server_switch main hold", json.dumps({"url": "https://chatgpt.com/"}))
    assert json.loads(r.stdout)["reason"] == "held already"
    assert len((tmp_path / "selected").read_text().splitlines()) == 1
    # a hold has no end time: the daemon's round leaves it
    assert _switch(tmp_path, "swap_round").returncode == 0
    assert (tmp_path / "run/swap").exists()


def test_agent_holds_elsewhere_when_urltests_server_is_to_be_avoided(tmp_path):
    (tmp_path / "delay.main-1-out").write_text("300")
    (tmp_path / "delay.main-2-out").write_text("100")
    r = _switch(tmp_path, "cmd_server_switch main hold",
                json.dumps({"url": "https://chatgpt.com/", "avoid": ["main-3-out", "main-2-out", "bad tag"]}))
    out = json.loads(r.stdout)
    assert out["switched"] and out["held"] and out["to"] == "main-1-out", out
    assert "main-2-out" not in out["results"]           # never tested: kept out
    assert (tmp_path / "run/swap").read_text().split("\t")[2] == "0"
    assert '"held":true' in (tmp_path / "events").read_text()


def test_a_move_of_a_held_rule_is_held_and_skips_bad_servers(tmp_path):
    (tmp_path / "delay.main-1-out").write_text("50")
    (tmp_path / "delay.main-2-out").write_text("200")
    r = _switch(tmp_path, "cmd_server_switch main", json.dumps({"url": "https://chatgpt.com/", "lease": 0, "avoid": ["main-1-out"]}))
    out = json.loads(r.stdout)
    assert out["to"] == "main-2-out" and out["held"], out
    assert (tmp_path / "run/swap").read_text().split("\t")[2] == "0"
    _switch(tmp_path, "swap_round")
    assert (tmp_path / "run/swap").exists()
    r = _switch(tmp_path, "cmd_server_switch main", json.dumps({"url": "https://chatgpt.com/", "lease": 30}))
    assert r.stderr.startswith("bad_request")


def test_daemon_tests_a_held_server_and_moves_it_after_two_failures(tmp_path):
    (tmp_path / "delay.main-3-out").write_text("80")
    _switch(tmp_path, "cmd_server_switch main hold", json.dumps({"url": "https://chatgpt.com/"}))
    p = json.loads((tmp_path / "proxies.json").read_text())
    p["proxies"]["main-urltest-out"]["now"] = "main-1-out"          # URLTest moved on; the rule stays
    p["proxies"]["main-1-out"] = {"history": [{"delay": 60}]}
    (tmp_path / "proxies.json").write_text(json.dumps(p))
    for _ in range(3):
        _switch(tmp_path, "swap_round")
    assert (tmp_path / "selected").read_text().splitlines() == ["main main-3-out"]     # its server answers: kept
    (tmp_path / "delay.main-3-out").unlink()                                          # now it does not
    _switch(tmp_path, "swap_round")
    assert (tmp_path / "selected").read_text().splitlines() == ["main main-3-out"]     # once: not yet
    _switch(tmp_path, "heal_wan() { return 1; }; swap_round")
    assert (tmp_path / "selected").read_text().splitlines() == ["main main-3-out"]     # the line is down: stays
    _switch(tmp_path, "swap_round")
    assert (tmp_path / "selected").read_text().splitlines()[-1] == "main main-1-out"
    assert (tmp_path / "run/swap").read_text() == "main\tmain-1-out\t0\tmain-3-out\tchatgpt.com\n"
    assert not (tmp_path / "run/swap.fail.main").exists()
    ev = (tmp_path / "events").read_text()
    assert '"reason":"test"' in ev and '"held":true' in ev and '"to":"main-1-out"' in ev
    # its new server fails too, and URLTest has nothing that answers: it stays
    p = json.loads((tmp_path / "proxies.json").read_text())
    p["proxies"]["main-urltest-out"]["now"] = "main-1-out"
    p["proxies"]["main-1-out"] = {"history": [{"delay": 0}]}
    (tmp_path / "proxies.json").write_text(json.dumps(p))
    for _ in range(3):
        _switch(tmp_path, "swap_round")
    assert (tmp_path / "selected").read_text().splitlines()[-1] == "main main-1-out"


def test_no_jq_regex_in_server_switch():
    """OpenWrt's jq is built without regex (test, match, sub...): they fail there."""
    from test_sites import _switch_code
    code = _switch_code()
    for f in ("test(", "match(", "capture(", "sub(", "splits("):
        assert f not in code, f


def test_agent_lists_server_hold():
    from test_sites import AGENT
    text = AGENT.read_text()
    assert text.count('"site-check","server-switch","server-hold","lists","load"]') == 2
    import re
    v = tuple(map(int, re.search(r'AGENT_VERSION="(\d+)\.(\d+)\.(\d+)"', text).groups()))
    assert v >= (0, 36, 0)


# --- manager: holds --------------------------------------------------------------------------

class HoldAgent:
    def __init__(self):
        self.calls = []

    async def call(self, name, *args, payload=None, timeout=60):
        self.calls.append((name, args, payload))
        if args[1:] == ("hold",):
            return {"section": args[0], "switched": False, "held": True, "to": "main-1-out"}
        return {"section": args[0], "switched": True, "from": "main-3-out", "to": "main-1-out"}


CFG = {"sections": [{"name": "main", "type": "section", "options": {
    "connection_type": "proxy", "proxy_config_type": "urltest", "user_domains": ["chatgpt.com"],
    "urltest_proxy_links": ["vless://a@one.example:443?fp=qq#One", "vless://b@two.example:443#Two"]}},
    {"name": "yt", "type": "section", "options": {"connection_type": "proxy", "proxy_config_type": "urltest"}}]}


def _hold_hub(tmp_path):
    db, hub, rt = _switch_hub(tmp_path, {})
    rt.agent = HoldAgent()
    rt.config = {"config": CFG, "fingerprint": "fp"}
    rt.status = {"fingerprint": "fp", "agent": {"capabilities": ["site-check", "server-switch", "server-hold"]}}
    hub._event = lambda rt, etype, data: db.add_event(rt.id, etype, data)
    return db, hub, rt


def test_held_rules_are_held_again_after_a_reload(tmp_path):
    db, hub, rt = _hold_hub(tmp_path)
    db.set_setting(f"hold:{rt.id}", ["main", "gone"])
    asyncio.run(hub.keep_holds(rt))
    assert rt.agent.calls == [("server-switch", ("main", "hold"), {"url": f"https://{sites.HOLD_SITE}/", "avoid": []})]
    asyncio.run(hub.keep_holds(rt))                 # tried a moment ago: not again yet
    assert len(rt.agent.calls) == 1
    rt.hold_after.clear()
    rt.status["switched"] = [{"section": "main", "server": "main-1-out", "hold": True}]
    asyncio.run(hub.keep_holds(rt))                 # held: nothing to do
    assert len(rt.agent.calls) == 1
    rt.status["switched"] = []
    rt.status["pins"] = [{"section": "main", "server": "main-2-out"}]
    asyncio.run(hub.keep_holds(rt))                 # pinned: the pin wins
    assert len(rt.agent.calls) == 1
    # an old agent cannot hold
    rt.status = {"agent": {"capabilities": ["server-switch"]}}
    asyncio.run(hub.keep_holds(rt))
    assert len(rt.agent.calls) == 1


def test_a_held_rule_moves_with_no_end_time_and_never_to_a_bad_server(tmp_path):
    db, hub, rt = _hold_hub(tmp_path)
    db.set_setting(f"hold:{rt.id}", ["main"])
    db.set_setting(f"bad_servers:{rt.id}", {podkop.server_key("vless://a@one.example:443?fp=chrome#renamed"): {"until": time.time() + 60}})
    asyncio.run(hub.switch_server(rt, "main", "chatgpt.com", "test"))
    assert rt.agent.calls[-1] == ("server-switch", ("main",), {"url": "https://chatgpt.com/", "lease": 0, "avoid": ["main-1-out"]})
    rt.switch_after.clear()
    asyncio.run(hub.switch_server(rt, "yt", "youtube.com", "test"))     # not held: a lease, as before
    assert rt.agent.calls[-1][2] == {"url": "https://youtube.com/", "lease": sites.SWITCH_LEASE, "avoid": []}
    rt.status = {"agent": {"capabilities": ["server-switch"]}}            # an old agent: neither option
    rt.switch_after.clear()
    asyncio.run(hub.switch_server(rt, "main", "chatgpt.com", "test"))
    assert rt.agent.calls[-1][2] == {"url": "https://chatgpt.com/", "lease": sites.SWITCH_LEASE}


def test_a_held_rule_moves_even_with_automatic_moves_off(tmp_path):
    db, hub, rt = _hold_hub(tmp_path)
    rt.agent = SwitchAgentAll = type("A", (), {})()
    calls = []

    async def call(name, *args, payload=None, timeout=60):
        calls.append((name, args))
        if name == "site-check":
            return {d: {"ip": "198.18.0.1", "exit": 28, "code": 0, "seconds": 10} for d in payload["domains"]}
        return {"section": args[0], "switched": True, "to": "main-2-out"}
    SwitchAgentAll.call = call
    opts = dict(sites.DEFAULTS, auto_switch=False)

    async def go():
        for _ in range(2):
            await hub.check_sites(rt, opts)
            await asyncio.sleep(0)
    asyncio.run(go())
    assert not [c for c in calls if c[0] == "server-switch"]
    db.set_setting(f"hold:{rt.id}", ["main"])
    rt.site_fails.clear()
    asyncio.run(go())
    assert [c for c in calls if c[0] == "server-switch"] == [("server-switch", ("main",))]


# --- manager: bad servers --------------------------------------------------------------------

LINE = ("[1 5.0s] connection: open connection to {dest}:443 using outbound/urltest[main-urltest-out]: "
        "outbound/vless[{tag}]: dial tcp 82.70.58.5:443: i/o timeout | request destination={dest}:443 outbound=main-urltest-out")


def _burst(hub, rt, tag="main-1-out", n=3):
    for i in range(n):
        hub._server_error(rt, reliability.log_observation(LINE.format(tag=tag, dest=f"site{i}.example")))


def test_two_bursts_in_a_day_keep_a_server_out(tmp_path, monkeypatch):
    db, hub, rt = _hold_hub(tmp_path)
    now = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    _burst(hub, rt, n=10)               # one burst, however many lines
    assert not hub.bad_servers(rt.id, now[0])
    now[0] += sites.ERRORS_SECONDS + 1
    _burst(hub, rt)
    bad = hub.bad_servers(rt.id, now[0])
    assert list(bad) == ["vless://a@one.example:443"]
    assert bad["vless://a@one.example:443"]["until"] == now[0] + sites.BAD_DAYS * 86400
    assert [e["type"] for e in db.events(rt.id)] == ["server_bad"]
    # kept out of the nightly pick, whatever fingerprint the probe's link has
    db.set_auto_rule(rt.id, "main", podkop.check_auto_rule({"top": 5}))
    rows = [{"link": "vless://a@one.example:443?fp=chrome#One", "verdict": "GOOD", "ping": 50, "speed": 90, "country": "SE"},
            {"link": "vless://b@two.example:443#Two", "verdict": "GOOD", "ping": 60, "speed": 80, "country": "SE"}]
    assert hub.auto_picks(rt.id, {"rows": rows})["main"]["links"] == ["vless://b@two.example:443#Two"]
    assert hub.forgive(rt.id, "vless://a@one.example:443") and not hub.bad_servers(rt.id, now[0])
    assert len(hub.auto_picks(rt.id, {"rows": rows})["main"]["links"]) == 2


def test_errors_of_many_servers_at_once_are_the_line_not_the_servers(tmp_path, monkeypatch):
    db, hub, rt = _hold_hub(tmp_path)
    now = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    for _ in range(2):
        rt.server_errors["yt-1-out"] = [(now[0], "x")]
        rt.server_errors["yt-2-out"] = [(now[0], "y")]
        _burst(hub, rt)
        now[0] += sites.ERRORS_SECONDS + 1
    assert not hub.bad_servers(rt.id, now[0])


def test_eof_and_resets_count_as_server_errors():
    for msg in ("outbound/vless[main-4-out]: EOF", "read tcp 1.2.3.4:5->6.7.8.9:443: read: connection reset by peer"):
        obs = reliability.log_observation(f"[1 50ms] connection: open connection to x.com:443 using outbound/urltest[main-urltest-out]: {msg}")
        assert obs and obs["kind"] == "transport", msg


def test_server_key():
    assert podkop.server_key("vless://u@h:443?type=tcp&fp=qq&sni=a#Name") == podkop.server_key("vless://u@h:443?sni=a&fp=chrome&type=tcp")
    assert podkop.server_key("vless://u@h:443#a") != podkop.server_key("vless://u@h:8443#a")


# --- manager: switches counted ----------------------------------------------------------------

def test_switches_are_counted_only_where_traffic_follows(tmp_path):
    db, hub, rt = _hold_hub(tmp_path)
    sw = "outbound/urltest[{g}-urltest-out]: switched from outbound {g}-1-out to {g}-2-out"
    for g in ("main", "main", "yt"):
        hub._urltest_switch(rt, reliability.log_observation(sw.format(g=g)))
    rt.status["switched"] = [{"section": "yt", "server": "yt-1-out", "hold": True}]
    rt.status["pins"] = [{"section": "pinned", "server": "pinned-1-out"}]
    hub._urltest_switch(rt, reliability.log_observation(sw.format(g="pinned")))     # pinned: neither
    hub._urltest_switch(rt, reliability.log_observation(sw.format(g="yt")))      # held: URLTest's move changes nothing
    hub._on_message(rt, {"type": "server_switched", "section": "yt", "from": "yt-1-out", "to": "yt-2-out"})
    assert db.switch_counts(rt.id, 0) == {"main": 2, "yt": 2}


# --- logs ---------------------------------------------------------------------------------------

def test_vpn_errors_while_its_tunnel_is_down_are_noise():
    line = ("Tue Dec  8 15:17:00 2026 daemon.err sing-box[1]: ERROR[0000] [3 1ms] connection: open connection to x.example:443 "
            "using outbound/direct[vpn_1-out]: dial tcp 172.20.0.1:443: route ip+net : no such network interface")
    assert podkop.parse_log(line)["level"] == "noise"


def test_web_hold_switches_bad_servers_and_log_ranges(tmp_path, monkeypatch):
    from test_web import H, FakeHub, FakeRouter, client

    class A:
        calls = []

        async def call(self, name, *args, **kw):
            self.calls.append((name, args))
            return {"held": True}
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        rt = FakeRouter()
        rt.agent, rt.hold_after, rt.sites, rt.wake = A(), {}, {}, asyncio.Event()
        rt.config = {"config": CFG, "fingerprint": "fp"}
        rt.status = {"agent": {"capabilities": ["server-switch"]}}
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        assert c.put("/api/routers/1/hold", headers=H, json={"section": "main", "on": True}).status_code == 409
        rt.status = {"agent": {"capabilities": ["server-switch", "server-hold"]}}
        assert c.put("/api/routers/1/hold", headers=H, json={"section": "main", "on": True}).json() == {"held": ["main"]}
        assert c.get("/api/routers/1/heal", headers=H).json()["held"] == ["main"]
        rt.status["switched"] = [{"section": "main", "server": "main-1-out", "hold": True}]
        assert c.put("/api/routers/1/hold", headers=H, json={"section": "main", "on": False}).json() == {"held": []}
        assert ("server-switch", ("main", "auto")) in A.calls
        c.db.add_switch(1, "main", "main-1-out", "main-2-out", "urltest")
        c.db.add_switch(1, "main", "main-2-out", "main-1-out", "urltest", t=time.time() - 3 * 86400)
        assert c.get("/api/routers/1/switches", headers=H).json()["rules"] == [
            {"rule": "main", "day": 1, "week": 2, "held": False}, {"rule": "yt", "day": 0, "week": 0, "held": False}]
        c.db.set_setting("bad_servers:1", {"vless://a@one.example:443": {"name": "One", "rule": "main", "since": 1, "until": time.time() + 99}})
        assert [b["name"] for b in c.get("/api/routers/1/bad-servers", headers=H).json()] == ["One"]
        assert c.delete("/api/routers/1/bad-servers", headers=H, params={"key": "vless://a@one.example:443"}).status_code == 200
        assert c.get("/api/routers/1/bad-servers", headers=H).json() == []
        for i, t in enumerate((100.0, 200.0, 300.0)):
            c.db.x("INSERT INTO logs (router_id, t, line, source, level) VALUES (1, ?, ?, 'agent', 'info')", t, f"line {i}")
        rows = c.get("/api/routers/1/logs", headers=H, params={"since": 150, "until": 250}).json()
        assert [r["line"] for r in rows] == ["line 1"]
        rows = c.get("/api/routers/1/logs", headers=H, params={"since": 150, "limit": 1}).json()
        assert [r["line"] for r in rows] == ["line 1"]          # from that time on, not the newest
        r = c.get("/api/routers/1/logs.txt", params={"since": 150})            # a plain link: no header
        assert r.text.count("\n") == 2 and "line 2" in r.text and "attachment" in r.headers["content-disposition"]
