"""1.72.0, Logs, the server's half: a VPN that is off is visible, the problems
in plain words, messages for reading, and the lines the manager missed."""
import asyncio
import datetime as dt
import json
import re
import time

import pytest
from test_schedule import _hub

from podkop_manager import podkop, reliability
from podkop_manager.agent import AgentError
from podkop_manager.db import DB

SB = "Tue Dec 22 15:23:14 2026 daemon.err sing-box[1]: "
NO_IF = "route ip+net : no such network interface"
VPN_OPEN = SB + ("ERROR[0000] [7 14ms] connection: open connection to {}:443 using outbound/direct[vpn_1-out]: "
                 "lookup x: dial UDP connection: dial udp 192.0.2.60:53: " + NO_IF)
VPN_DNS = SB + ("ERROR[0000] dns: server vpn_1-domain-resolver: 4 more exchanges failed in 10s, the last for {}. IN A: "
                "dial UDP connection: dial udp 192.0.2.60:53: " + NO_IF)
VPN_PTR = SB + "ERROR[0000] [7 1ms] dns: server vpn_1-domain-resolver: exchange failed for lb._dns-sd._udp.0.2.0.192.in-addr.arpa. IN PTR: dial udp 192.0.2.60:53: " + NO_IF
SERVER = SB + ("ERROR[0000] [8 5.0s] connection: open connection to {}:443 using outbound/urltest[main-urltest-out]: "
               "outbound/vless[{}]: context deadline exceeded | request destination={}:443 outbound=main-urltest-out")
UDP = SB + ("ERROR[0000] [9 5.0s] connection: listen packet connection using  using outbound/urltest[main-urltest-out]: "
            "outbound/vless[main-2-out]: context deadline exceeded | request outbound=main-urltest-out")
ONE = SB + "ERROR[0000] [1 5.0s] dns: server dns-server: exchange failed for {}. IN A: context deadline exceeded"
MORE = SB + "ERROR[0000] dns: server dns-server: {} more exchanges failed in 10s, the last for {}. IN A: context deadline exceeded"
PAUSED = SB + ("WARN[0000] [1 5.0s] dns: provider DNS does not answer for server dns-server "
               "(context deadline exceeded), no fallback for it for 1m0s")
DOWN = SB + "WARN[0000] dns: server dns-server failed 2 times in a row (timeout), answering from provider DNS 192.0.2.53 until it is back"
DOWN_0901 = SB + "WARN[0000] dns: server dns-server failed 2 times in a row: queries to it fail at once"
CFG = {"sections": [
    {"name": "settings", "type": "settings", "options": {}},
    {"name": "meta", "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "outbound", "outbound_json": json.dumps({"type": "selector", "outbounds": ["main-out"]})}},
    {"name": "main", "type": "section", "options": {"connection_type": "proxy", "proxy_config_type": "urltest",
                                                    "urltest_proxy_links": [f"vless://u@s{i}.example.com:443#City {i}" for i in (1, 2)]}},
    {"name": "one", "type": "section", "options": {"connection_type": "proxy", "proxy_config_type": "url", "proxy_string": "vless://u@o.example.com:443#Only"}},
    {"name": "vpn_1", "type": "section", "options": {"connection_type": "vpn", "interface": "pkvpn"}},
    {"name": "wg", "type": "section", "options": {"connection_type": "vpn", "interface": "wg0"}}]}
T = 1_797_000_000 // 3600 * 3600


# --- a VPN that is off is no noise ------------------------------------------------------------------

def test_errors_of_a_vpn_that_is_down_keep_their_level():
    for line in (VPN_OPEN.format("a.example.com"), VPN_DNS.format("a.example.com")):
        assert podkop.parse_log(line)["level"] == "error"
    assert podkop.parse_log(VPN_PTR)["level"] == "noise"                    # still a reverse lookup


def test_stored_errors_of_a_vpn_get_their_level_back_once(tmp_path):
    db = DB(tmp_path / "m.db")
    rid = db.add_router("home", "router", 22, "ssh-ed25519 AAAA")
    routine = "Tue Dec 22 13:13:00 2026 user.notice podkop: [info] ✅ DNS check passed"
    for line in (VPN_OPEN.format("a.example.com"), VPN_DNS.format("a.example.com"), VPN_PTR, routine):
        db.add_log(rid, line, "sing-box", "noise")
    db.set_setting("logs_vpn_upto", None)                                 # a database of 1.71
    db.conn.close()
    db = DB(tmp_path / "m.db")
    assert [r["level"] for r in db.logs(rid)] == ["error", "error", "noise", "noise"]
    db.x("UPDATE logs SET level = 'noise'")
    db.conn.close()
    assert {r["level"] for r in DB(tmp_path / "m.db").logs(rid)} == {"noise"}       # not at every start


def test_a_vpn_that_is_down_moves_nothing_and_is_no_incident(tmp_path):
    db, hub, rt, rid = _hub(tmp_path)
    rt.config = {"config": CFG, "fingerprint": "fp"}
    for i in range(6):
        for line in (VPN_OPEN, VPN_DNS):
            hub._on_message(rt, {"type": "log", "line": line.format(f"s{i}.example.com")})
    assert [r["level"] for r in db.logs(rid)] == ["error"] * 12
    assert db.q("SELECT * FROM incidents") == [] == db.q("SELECT * FROM observations")
    assert rt.server_errors == {} == rt.recent_bad and db.q("SELECT * FROM events") == []
    # other failures still count
    hub._on_message(rt, {"type": "log", "line": SERVER.format("x.example.com", "main-1-out", "x.example.com")})
    assert len(rt.server_errors["main-1-out"]) == 1 and len(db.q("SELECT * FROM incidents")) == 1


# --- the problems --------------------------------------------------------------------------------------

def _problems(lines, events=(), now=T + 100, config=CFG):
    """lines: texts (one a second from T on) or (t, text)."""
    rows = [x if isinstance(x, tuple) else (T + i, x) for i, x in enumerate(lines)]
    rows = [{"t": t, "line": x, "level": podkop.parse_log(x)["level"]} for t, x in rows]
    out = reliability.log_problems(rows, config, [{"t": t, "type": typ, "data": d} for t, typ, d in events], now)
    for p in out:         # its key selects exactly its lines (a burst of DNS failures is one line for many)
        assert p["kind"] == "dns_name" or sum(_key(r["line"]) == p["key"] for r in rows) == p["count"], p
        assert not re.search(r"[#\0*]|outbound|dial tcp", p["title"]), p["title"]
    assert len({p["title"] for p in out}) == len(out) == len({p["key"] for p in out}), [p["title"] for p in out]
    return out


def _key(line):
    return reliability.problem_key(podkop.parse_log(line))


def test_a_vpn_that_is_off_is_one_problem():
    lines = [VPN_OPEN.format("a.example.com")] * 3 + [VPN_DNS.format("a.example.com"), VPN_OPEN.format("b.example.com")]
    (p,) = _problems(lines, [(T - 900, "vpn", {"enabled": False})])
    assert p == {"kind": "vpn", "title": "The VPN is switched off", "detail": "Sites of rule vpn_1 do not open.", "rule": "vpn_1",
                 "tag": None, "server": None, "count": 5, "first": T, "last": T + 4, "active": True, "still": True,
                 "names": {"a.example.com": 4, "b.example.com": 1}, "worst_hour": {"t": T, "count": 5}, "udp": 0, "key": "vpn|vpn_1", "page": "vpn"}


ON, OFF = ("vpn", {"enabled": True}), ("vpn", {"enabled": False})


@pytest.mark.parametrize("events,now,title,active", [
    ([], T + 100, "The VPN is not connected", True),
    ([(T - 9000, *OFF), (T - 900, *ON)], T + 100, "The VPN is not connected", True),
    ([(T - 900, *ON), (T - 600, "vpn_down", {})], T + 100, "The VPN lost its connection", True),
    ([(T - 900, "vpn_down", {}), (T - 600, *OFF)], T + 100, "The VPN is switched off", True),
    ([(T - 900, *OFF)], T + 7200, "The VPN is switched off", False),                       # still off
    ([(T - 900, *OFF), (T + 60, *ON)], T + 100, "The VPN was switched off", False),        # on again
    ([(T - 900, *OFF), (T - 20, *ON)], T + 100, "The VPN was switched off", False),        # ... its tunnel took a moment
    ([(T - 900, "vpn_down", {}), (T + 60, "vpn_up", {})], T + 100, "The VPN lost its connection", False),
    ([(T - 90000, *ON)], T + 900, "The VPN was not connected", False),                     # a short break without an event
    ([(T - 900, *OFF), (T + 200, *ON)], T + 100, "The VPN is switched off", True),         # later than the time looked at
    # events that waited for the manager: the router's time counts
    ([(T + 90, "vpn", {"enabled": False, "agent_time": dt.datetime.fromtimestamp(T - 900, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})],
     T + 100, "The VPN is switched off", True),
])
def test_the_title_says_what_the_vpns_events_say(events, now, title, active):
    (p,) = _problems([VPN_OPEN.format("a.example.com")], events, now)
    assert (p["title"], p["active"]) == (title, active)
    assert p["detail"] == f"Sites of rule vpn_1 {'did' if ' was ' in title or events and events[-1][1] == 'vpn_up' else 'do'} not open."


def test_another_vpn_is_not_the_managers():
    (p,) = _problems([VPN_OPEN.replace("vpn_1", "wg").format("a.example.com")], [(T - 900, *OFF)])
    assert (p["rule"], p["title"], p["key"], p["page"]) == ("wg", "The VPN is not connected", "vpn|wg", "rules")


def test_two_rules_with_a_vpn_that_is_off_are_two_problems():
    got = _problems([VPN_OPEN.format("a.example.com"), VPN_OPEN.replace("vpn_1", "vpn_2").format("a.example.com")], [(T - 900, *OFF)])
    assert [p["title"] for p in got] == ["The VPN is switched off (rule vpn_1)", "The VPN is switched off (rule vpn_2)"]


def test_failures_per_server_name_the_rule_they_belong_to():
    lines = [(T + i, SERVER.format("a.example.com", "main-1-out", "a.example.com")) for i in range(5)]
    lines += [(T + 3600 + i, UDP) for i in range(2)] + [(T + 3600, SERVER.format("b.example.com", "main-2-out", "b.example.com"))]
    lines += [(T, SB + "ERROR[0000] [3 5.0s] connection: open connection to c.example.com:443 using outbound/vless[one-out]: i/o timeout")]
    lines += [(T, SB + "ERROR[0000] [3 5.0s] connection: open connection to 192.0.2.7:443 using outbound/direct[vpn_1-out]: dial tcp 192.0.2.7:443: connect: connection refused")]
    lines += [(T, "Tue Dec 22 15:23:14 2026 user.notice podkop: [info] nothing")]
    got = _problems(lines, now=T + 3700)
    assert [(p["kind"], p["rule"], p["tag"], p["server"], p["count"], p["udp"], p["active"], p["page"]) for p in got] == [
        ("server", "main", "main-2-out", "City 2", 3, 2, True, "usage"), ("server", "main", "main-1-out", "City 1", 5, 0, False, "usage"),
        ("server", "one", "one-out", "Only", 1, 0, False, "usage"), ("server", "vpn_1", None, None, 1, 0, False, "vpn")]
    assert got[0]["title"] == "Server City 2 of rule main does not answer" and got[3]["title"] == "Sites of rule vpn_1 refuse the connection"
    assert got[0]["detail"] == "Some sites of rules main, meta did not open."          # meta sends through main's servers
    assert got[1]["worst_hour"] == {"t": T, "count": 5} and got[1]["names"] == {"a.example.com": 5}
    assert got[3]["names"] == {"192.0.2.7": 1}
    # the router's settings are not read yet: the tag is the name
    (p,) = _problems([lines[0]], config={})
    assert (p["rule"], p["tag"], p["server"], p["title"]) == ("main", "main-1-out", None, "Server main-1-out of rule main does not answer")


def test_names_without_a_dns_answer():
    a, b = "a.example.com", "b.example.com"
    names, server = _problems([ONE.format(a), MORE.format(15, a), ONE.format(b), PAUSED, PAUSED])
    assert (names["kind"], names["title"], names["count"], names["names"]) == ("dns_name", "No DNS answer for site names", 17, {a: 16, b: 1})
    assert (server["kind"], server["title"], server["count"]) == ("dns_server", "The DNS server and the provider's DNS did not answer", 2)
    # another cause, and another DNS server, are other problems
    refused = ONE.replace("context deadline exceeded", "read udp 192.0.2.1:5->192.0.2.2:53: read: connection refused")
    assert [p["title"] for p in _problems([ONE.format(a), refused.format(a), ONE.format(a).replace("dns-server", "other"), PAUSED.replace("dns-server", "other"), PAUSED])] == [
        "No DNS answer for site names", "No DNS answer for site names: the connection was refused", "No DNS answer for site names (DNS server other)",
        "The DNS server other and the provider's DNS did not answer", "The DNS server and the provider's DNS did not answer"]
    (p,) = _problems([ONE.format(a).replace("dns-server", "vpn_1-domain-resolver")])       # the VPN is up, its DNS server silent
    assert (p["kind"], p["rule"], p["page"]) == ("dns_name", "vpn_1", "rules")
    assert p["title"] == "No DNS answer for site names of rule vpn_1"


def test_a_failed_lookup_in_another_programs_line_is_its_text():
    (p,) = _problems([ONE.format("a.example.com").replace("sing-box[1]", "podkop-engine")])
    assert (p["kind"], p["title"]) == ("other", "engine: dns: server dns-server: exchange failed for a.example.com. IN A: context deadline exceeded")


def test_a_dns_server_that_failed_itself():
    (p,) = _problems([DOWN, DOWN_0901])
    assert (p["kind"], p["title"], p["count"], p["names"], p["page"]) == ("dns_server", "The DNS server did not answer", 2, {}, None)


def test_other_errors_are_grouped_by_their_text():
    direct = SB + "ERROR[0000] [{} 5.0s] connection: open connection to {}:{} using outbound/direct[direct-out]: dial tcp 192.0.2.{}:443: i/o timeout"
    lines = [direct.format(i, f"s{i}.example.com", 80 + i, i) for i in range(3)]
    lines += ["Tue Dec 22 15:23:14 2026 user.notice podkop: [error] ❌ Lists update failed",
              "Tue Dec 22 15:23:14 2026 daemon.err podkop-vpn[1]: TLS Error: TLS handshake failed",
              SB + "WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-1-out to main-2-out"]        # no error
    got = _problems(lines)
    assert [(p["kind"], p["title"], p["count"], p["page"]) for p in got] == [
        ("other", "Sites opened directly do not answer", 3, None), ("other", "podkop: Lists update failed", 1, None),
        ("other", "OpenVPN: TLS Error: TLS handshake failed", 1, "vpn")]
    assert got[0]["names"] == {f"s{i}.example.com": 1 for i in range(3)}
    many = [f"Tue Dec 22 15:23:14 2026 user.notice podkop: [error] {'x' * i} broke" for i in range(1, 15)]
    assert len(_problems(many + [VPN_OPEN.format("a.example.com")])) == 11                    # 10 at most, and the VPN


def test_connections_that_were_cut_are_one_problem():
    cut = SB + "ERROR[0000] [{} 5m2s] connection: connection {} closed: {}"
    lost, other = "http2: client connection lost", "http2: server sent GOAWAY and closed the connection; LastStreamID={}, ErrCode=NO_ERROR"
    lines = [cut.format(1, "download", lost), cut.format(2, "upload", lost), cut.format(3, "download", other.format(7))]
    (p,) = _problems(lines)
    assert (p["title"], p["detail"], p["count"]) == ("Open connections were cut", "The most common reason: the connection was lost.", 3)
    (p,) = _problems(lines[:1])
    assert (p["title"], p["detail"]) == ("Open connections were cut", "The reason: the connection was lost.")
    # the line says which server or rule it was: a problem of its own
    more = [lines[0] + f" | request destination=a.example.com:443 outbound={tag}" for tag in ("main-1-out", "vpn_1-out", "direct-out")]
    assert [p["title"] for p in _problems(lines + more)] == [
        "Open connections were cut", "Open connections through server City 1 of rule main were cut", "Open connections of rule vpn_1 were cut",
        "Open direct connections were cut"]


SITE = SB + "ERROR[0000] [{} 5ms] connection: open connection to {}:{} using outbound/direct[{}-out]: {}"
REFUSED = "dial tcp 192.0.2.{0}:{0}: connect: connection refused"


@pytest.mark.parametrize("reason,title", [
    (REFUSED, "Sites of rule vpn_1 refuse the connection"),
    ("dial tcp 192.0.2.{0}:443: i/o timeout", "Sites of rule vpn_1 do not answer"),
    ("read tcp 192.0.2.1:{0}->192.0.2.2:443: read: connection reset by peer", "Sites of rule vpn_1 break off the connection"),
    ("dial tcp 192.0.2.{0}:443: connect: no route to host", "Sites of rule vpn_1 cannot be reached"),
    ("lookup s{0}.example.com: NXDOMAIN", "Sites of rule vpn_1 have no address"),
    ("lookup s{0}.example.com: context deadline exceeded", "Sites of rule vpn_1 do not open: no DNS answer in time"),
    # no known reason: its own text, without the addresses in front of it
    ("dial tcp 192.0.2.{0}:443: connect: something {0} new", "Sites of rule vpn_1 do not open: something 4 new"),
])
def test_one_kind_of_failure_is_one_problem_with_a_readable_title(reason, title):
    (p,) = _problems([SITE.format(i, f"s{i}.example.com", 440 + i, "vpn_1", reason.format(i)) for i in range(5)])
    assert (p["title"], p["count"], p["rule"], p["names"]) == (title, 5, "vpn_1", {f"s{i}.example.com": 1 for i in range(5)})


def test_names_without_an_address_are_one_problem():
    (p,) = _problems([SITE.format(i, f"s{i}.example.com", 443, "vpn_1", f"lookup s{i}.example.com: {why}") for i, why in enumerate(("NXDOMAIN", "empty result", "NXDOMAIN"))])
    assert (p["title"], p["detail"], p["count"]) == ("Sites of rule vpn_1 have no address", "The DNS server knows no address for these names.", 3)


def test_other_rules_servers_and_causes_stay_apart():
    site = "a.example.com"
    lines = [SITE.format(1, site, 443, rule, REFUSED.format(1)) for rule in ("vpn_1", "vpn_2", "direct")]
    lines += [SITE.format(1, site, 443, "vpn_1", "i/o timeout")]
    lines += [SERVER.format(site, tag, site) for tag in ("main-1-out", "main-2-out", "video-1-out")]
    lines += [SERVER.format(site, "main-1-out", site).replace("context deadline exceeded", why) for why in ("connect: connection refused", "context canceled")]
    lines += [f"Tue Dec 22 15:23:14 2026 user.notice podkop: [error] {x}: list {i} failed after {i}m1s" for x in ("Rule 'main'", "Rule 'video'", "vpn_1", "vpn_2") for i in (1, 2)]
    config = {"sections": [*CFG["sections"], {"name": "video", "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "urltest", "urltest_proxy_links": ["vless://u@v1.example.com:443#City 1", "vless://u@v2.example.com:443#City 1"]}}]}
    assert sorted(p["title"] for p in _problems(lines, config=config)) == sorted([
        "Sites of rule vpn_1 refuse the connection", "Sites of rule vpn_2 refuse the connection", "Sites opened directly refuse the connection",
        "Sites of rule vpn_1 do not answer", "Server City 1 of rule main does not answer", "Server City 2 of rule main does not answer",
        "Server City 1 (video-1-out) of rule video does not answer",                       # (two servers have this name)
        "Server City 1 of rule main refuses the connection",
        "Connections through server City 1 of rule main fail: cancelled before it opened",
        *(f"podkop: {x}: list 2 failed after 2m1s" for x in ("Rule 'main'", "Rule 'video'", "vpn_1", "vpn_2"))])


def test_ten_names_at_most_and_nothing_from_nothing():
    (p,) = _problems([VPN_OPEN.format(f"s{i % 12}.example.com") for i in range(20)])
    assert len(p["names"]) == 10 and list(p["names"].values())[:8] == [2] * 8 and p["count"] == 20
    assert _problems([]) == []


def test_a_hundred_thousand_lines_are_quick():
    kinds = [VPN_OPEN.format("a.example.com"), SERVER.format("b.example.com", "main-1-out", "b.example.com"), MORE.format(3, "c.example.com"), UDP,
             SB + "ERROR[0000] [3 5m2s] connection: connection download closed: http2: client connection lost"]
    rows = [{"t": T + i / 10, "line": kinds[i % 5], "level": "error"} for i in range(100_000)]
    t = time.process_time()
    assert sum(p["count"] for p in reliability.log_problems(rows, CFG, [], T + 10_000)) == 100_000 + 2 * 20_000
    assert time.process_time() - t < 5          # (0.8 s on a desktop)


def _client(tmp_path):
    from test_web import client
    c = client(tmp_path, with_router=True)
    c.post("/login", data={"user": "admin", "password": "secret-pass"})
    return c


def test_the_problems_api(tmp_path):
    with _client(tmp_path) as c:
        now = time.time()
        for i in range(3):
            c.db.add_log(1, SERVER.format("a.example.com", "main-4-out", "a.example.com"), "sing-box", "error")
        c.db.add_log(1, VPN_OPEN.format("b.example.com"), "sing-box", "error")
        c.db.add_log(1, PAUSED, "sing-box", "warn")
        c.db.add_logs(1, [(now - 2 * 86400, VPN_OPEN.format("old.example.com"), "sing-box", "error")])
        c.db.add_event(1, "vpn", {"enabled": False}, t=now - 60)
        c.db.add_switch(1, "main", "main-1-out", "main-2-out", "urltest")
        d = c.get("/api/routers/1/logs/problems").json()
        assert set(d) == {"since", "until", "lines", "problems", "switches"} and d["until"] - d["since"] == 86400
        assert d["lines"] == 5 and d["switches"] == {"main": 1}
        assert [(p["kind"], p["count"], p["active"]) for p in d["problems"]] == [("server", 3, True), ("vpn", 1, True), ("dns_server", 1, True)]
        assert d["problems"][1]["title"] == "The VPN is switched off"
        d = c.get(f"/api/routers/1/logs/problems?since={now - 3 * 86400}&until={now - 86400}").json()
        assert [(p["title"], p["names"], p["active"]) for p in d["problems"]] == [("The VPN is not connected", {"old.example.com": 1}, False)]
        assert c.get("/api/routers/1/logs/summary").status_code == 404 == c.get("/api/routers/7/logs/problems").status_code


def test_the_lines_of_a_problem_are_its_own(tmp_path):
    fallback = SB + "WARN[0000] dns: no provider DNS fallback for server vpn_1-domain-resolver: bind_interface pkvpn of outbound vpn_1-out"
    off = [VPN_OPEN.format("a.example.com"), VPN_DNS.format("b.example.com")] * 2
    refused = [SITE.format(i, "c.example.com", 443, "vpn_1", REFUSED.format(i)) for i in range(3)]
    lines = [*refused, SITE.format(1, "d.example.com", 443, "vpn_1", "lookup d.example.com: NXDOMAIN"), fallback, PAUSED, MORE.format(15, "e.example.com"), *off,
             SB + "WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-4-out to main-1-out", SERVER.format("f.example.com", "main-4-out", "f.example.com")]
    with _client(tmp_path) as c:
        t = time.time() - 600
        c.db.add_logs(1, [(t + i, x, "sing-box", podkop.parse_log(x)["level"]) for i, x in enumerate(lines)])
        found = {p["title"]: p for p in c.get("/api/routers/1/logs/problems").json()["problems"]}
        get = lambda key, **more: c.get("/api/routers/1/logs", params={"problem": key, "since": t - 60, "until": t + 60, **more}).json()  # noqa: E731
        assert [r["line"] for r in get(found["The VPN is not connected"]["key"])] == off
        assert [r["line"] for r in get(found["Sites of rule vpn_1 refuse the connection"]["key"])] == refused
        for p in found.values():
            rows = get(p["key"], level="warn,error")
            assert len(rows) == (1 if p["kind"] == "dns_name" else p["count"]), p
            assert {r["problem"] for r in rows} == {p["key"]} and (rows[0]["t"], rows[-1]["t"]) == (p["first"], p["last"])
        # the other filters go with it, the limit counts its lines, and the file has the same ones
        key = found["The VPN is not connected"]["key"]
        assert [r["line"] for r in get(key, q="b.example", limit=1)] == [off[3]]
        assert [r["line"] for r in c.get("/api/routers/1/logs", params={"problem": key, "since": t - 60, "limit": 1}).json()] == off[:1]
        text = c.get("/api/routers/1/logs.txt", params={"problem": key}).text
        assert text.count("\n") == 5 and "c.example.com" not in text


def test_the_routers_own_log_has_the_time_too(tmp_path, monkeypatch):
    from test_web import FakeRouter

    class Agent:
        async def call(self, *args, **kwargs):
            return [VPN_OPEN.format("a.example.com")]
    with _client(tmp_path) as c:
        monkeypatch.setattr(FakeRouter, "agent", Agent())
        assert c.get("/api/routers/1/logs/recent").json()[0]["t"] is None                # its time zone is not known
        monkeypatch.setattr(FakeRouter, "status", {"router": {"utc_offset": "+0300"}})
        (r,) = c.get("/api/routers/1/logs/recent").json()
        assert r["t"] == dt.datetime(2026, 12, 22, 12, 23, 14, tzinfo=dt.timezone.utc).timestamp()
        assert r["short"]["why"] == "the VPN is not connected" and r["problem"] == "vpn|vpn_1"


# --- messages for reading -------------------------------------------------------------------------------

DIRECT = SB + "ERROR[0000] [3 1ms] connection: open connection to a.example.com:443 using outbound/direct[direct-out]: "


@pytest.mark.parametrize("line,what,via,why", [
    (VPN_OPEN.format("a.example.com"), "a.example.com:443", "vpn_1", "the VPN is not connected"),
    (VPN_DNS.format("a.example.com"), "a.example.com", "vpn_1", "the VPN is not connected (4 more failed in 10s)"),
    (SERVER.format("a.example.com", "main-4-out", "a.example.com"), "a.example.com:443", "main-4-out", "no answer in time"),
    (UDP, "UDP traffic", "main-2-out", "no answer in time"),
    (ONE.format("a.example.com"), "a.example.com", None, "no DNS answer in time"),
    (DIRECT + "dial tcp 192.0.2.1:443: connect: connection refused", "a.example.com:443", "direct", "the connection was refused"),
    (DIRECT + "read tcp 192.0.2.1:5->192.0.2.2:443: read: connection reset by peer", "a.example.com:443", "direct", "the connection was reset"),
    (DIRECT + "lookup a.example.com: NXDOMAIN", "a.example.com:443", "direct", "there is no such site name"),
    (DIRECT + "lookup a.example.com: empty result", "a.example.com:443", "direct", "the site name has no address"),
    (DIRECT + "lookup a.example.com: context deadline exceeded", "a.example.com:443", "direct", "no DNS answer in time"),
    (DIRECT + "dial tcp 192.0.2.1:443: " + NO_IF, "a.example.com:443", "direct", "the network interface is missing"),
    (DIRECT + "something new happened", "a.example.com:443", "direct", "something new happened"),
    (DIRECT + "x" * 300, "a.example.com:443", "direct", "x" * 119 + "…"),
    (SB + "ERROR[0000] [3 1m2s] connection: connection download closed: http2: client connection lost | request destination=a.example.com:443 outbound=main-out",
     "a.example.com:443", "main", "the connection was lost"),
    (SB + "WARN[0000] [3 0ms] router: connection to 198.18.0.9:443 refused: no fakeip record (it was flushed)",
     "198.18.0.9:443", None, "the router no longer knows which site this address stands for"),
])
def test_a_message_for_reading(line, what, via, why):
    assert podkop.short_log(podkop.parse_log(line)) == {"what": what, "via": via, "why": why}


@pytest.mark.parametrize("line", [
    PAUSED, DOWN, "no syslog line",
    SB + "WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-1-out to main-2-out",
    SB + "ERROR[0000] [3 1m2s] connection: connection download closed: http2: client connection lost",         # which one?
    SB + "INFO[0000] [3 0ms] outbound/vless[main-1-out]: outbound connection to a.example.com:443",             # no failure
    "Tue Dec 22 15:23:14 2026 user.notice podkop: [error] connection to github.com failed",
])
def test_no_message_where_the_line_is_as_good(line):
    assert podkop.short_log(podkop.parse_log(line)) is None


def test_rows_and_live_messages_have_it(tmp_path):
    (tmp_path / "live").mkdir()
    db, hub, rt, rid = _hub(tmp_path / "live")
    sent = []
    hub.publish = sent.append
    hub._on_message(rt, {"type": "log", "line": VPN_OPEN.format("a.example.com")})
    hub._on_message(rt, {"type": "log", "line": PAUSED})
    want = {"what": "a.example.com:443", "via": "vpn_1", "why": "the VPN is not connected"}
    assert [(m["short"], m["problem"]) for m in sent if m["type"] == "log"] == [(want, "vpn|vpn_1"), (None, "dns_server|dns-server")]
    with _client(tmp_path) as c:
        c.db.add_log(1, VPN_OPEN.format("a.example.com"), "sing-box", "error")
        c.db.add_log(1, PAUSED, "sing-box", "warn")
        rows = c.get("/api/routers/1/logs").json()
        assert [(r["short"], r["problem"]) for r in rows] == [(want, "vpn|vpn_1"), (None, "dns_server|dns-server")]
        assert set(rows[0]) == {"id", "router_id", "t", "line", "source", "level", "time", "msg", "short", "problem"}


# --- the lines the manager missed ------------------------------------------------------------------------

ZONE = dt.timezone(dt.timedelta(hours=5))


def _line(t, text="user.notice podkop-agent: line"):
    return f"{dt.datetime.fromtimestamp(t, ZONE).ctime()} {text}"


class Buffer:
    def __init__(self):
        self.lines, self.calls, self.during = [], [], None

    async def call(self, *args, payload=None, timeout=60):
        self.calls.append(args)
        if args[0] != "logs":
            raise AssertionError(args)
        lines = list(self.lines)
        if self.during:
            await self.during()
        if isinstance(self.lines, AgentError):
            raise self.lines
        return lines


@pytest.fixture
def missed(tmp_path, monkeypatch):
    from podkop_manager import hub as hub_module
    monkeypatch.setattr(hub_module, "FILL_DELAY", 0)
    monkeypatch.setattr(hub_module, "FILL_GAP", 0)
    db, hub, rt, rid = _hub(tmp_path)
    rt.agent, rt.online, rt.checked = Buffer(), True, time.time() + 5
    rt.status = {"uptime": 864000, "clock_off": 2, "router": {"utc_offset": "+0500"}}
    hub.sent = []
    hub.publish = hub.sent.append

    def fill(lines=None, during=None):
        """The log stream starts: hello, then the fill."""
        rt.agent.lines, rt.agent.during = lines if lines is not None else rt.agent.lines, during

        async def go():
            hub._on_message(rt, {"type": "hello", "boot": "b"})
            await rt.fill_task
        hub.sent.clear()
        asyncio.run(go())
        return [m for m in hub.sent if m["type"] in ("log", "logs_filled", "event", "reliability")]
    return db, hub, rt, rid, fill


def test_missed_lines_are_stored_with_the_routers_time(missed):
    db, hub, rt, rid, fill = missed
    now = int(time.time())
    lines = [_line(now - 7200, "user.notice podkop-agent: one"), _line(now - 7100, VPN_OPEN.format("a.example.com")[25:]),
             _line(now - 60, "user.notice podkop: [info] ✅ DNS check passed")]
    assert fill(lines) == [{"type": "logs_filled", "router_id": rid, "count": 3}]        # one message, also with an empty database
    assert rt.agent.calls == [("logs", "5000")]
    rows = db.logs(rid)
    assert [(r["t"], r["source"], r["level"]) for r in rows] == [(now - 7200, "agent", "info"), (now - 7100, "sing-box", "error"), (now - 60, "podkop", "noise")]
    assert rows[1]["line"] == lines[1] + " | request destination=a.example.com:443 outbound=vpn_1-out"        # like a live line
    # the next start of the stream: nothing is missing, nothing is said
    assert fill() == [] and len(db.logs(rid)) == 3


def test_stored_lines_are_not_stored_again(missed):
    db, hub, rt, rid, fill = missed
    now = int(time.time())
    err = _line(now - 5, VPN_OPEN.format("a.example.com")[25:])
    same = _line(now - 4)
    for line in (err, same):
        hub._on_message(rt, {"type": "log", "line": line})
    # the same text three times in one second is legal: two of them are missing
    assert fill([_line(now - 90), err, same, same, same])[-1]["count"] == 3
    assert [podkop.raw_line(r["line"]) for r in db.logs(rid)].count(same) == 3 and len(db.logs(rid)) == 5
    assert fill() == []


def test_lines_that_arrive_during_the_fetch(missed):
    db, hub, rt, rid, fill = missed
    now = int(time.time())
    live = [_line(now, f"user.notice podkop-agent: live {i}") for i in range(3)]

    async def during():
        hub._on_message(rt, {"type": "log", "line": live[0]})
    got = fill([_line(now - 50), live[0], live[1]], during)
    assert [m["type"] for m in got] == ["log", "logs_filled"] and got[1]["count"] == 2
    # one that was in the buffer and still on its way in the stream: once; a new one as always
    hub.sent.clear()
    for line in (live[1], live[2]):
        hub._on_message(rt, {"type": "log", "line": line})
    assert [m["line"] for m in hub.sent if m["type"] == "log"] == [live[2]]
    assert sorted(r["line"] for r in db.logs(rid)) == sorted([_line(now - 50), *live])
    hub._on_message(rt, {"type": "log", "line": live[1]})        # the same text once more: a new line
    assert len(db.logs(rid)) == 5


def test_a_late_live_line_still_counts_as_a_failure(missed):
    db, hub, rt, rid, fill = missed
    line = _line(int(time.time()), podkop.raw_line(SERVER.format("x.example.com", "main-1-out", "x.example.com"))[25:])
    fill([line])
    assert rt.server_errors == {}
    hub._on_message(rt, {"type": "log", "line": line})
    assert len(rt.server_errors["main-1-out"]) == 1 and len(db.logs(rid)) == 1


def test_missed_lines_start_nothing(missed, monkeypatch):
    db, hub, rt, rid, fill = missed
    for name in ("observe", "_server_error", "_urltest_switch", "_notify", "switch_server"):
        monkeypatch.setattr(hub, name, lambda *a, name=name, **k: pytest.fail(name))
    now = int(time.time())
    lines = [_line(now - 100 + i, podkop.raw_line(SERVER.format(f"s{i}.example.com", "main-1-out", ""))[25:]) for i in range(9)]
    lines.append(_line(now - 80, "daemon.err sing-box[1]: WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-1-out to main-2-out"))
    assert fill(lines) == [{"type": "logs_filled", "router_id": rid, "count": 10}]
    assert db.q("SELECT * FROM events") == [] == db.q("SELECT * FROM switches") and rt.server_errors == {}


def test_older_lines_stored_later_are_in_their_place(missed):
    db, hub, rt, rid, fill = missed
    now = int(time.time())
    db.add_logs(rid, [(now - 500, "before", "agent", "info"), (now - 1, "after", "agent", "info")])
    a, b = _line(now - 300, "user.notice podkop-agent: a"), _line(now - 300, "user.notice podkop-agent: b")
    fill([a, b])
    order = ["before", a, b, "after"]
    assert [r["line"] for r in db.logs(rid)] == order
    assert [r["line"] for r in db.logs(rid, limit=2)] == order[2:] and [r["line"] for r in db.logs(rid, limit=2, first=True)] == order[:2]
    # a start of the next manager: what counts as noise is looked for in the lines stored late too
    db.x("UPDATE logs SET line = ? WHERE line = ?", VPN_PTR, a)
    db.migrate()
    assert [r["level"] for r in db.logs(rid)] == ["info", "noise", "info", "info"]


def test_the_downloaded_log_and_the_report_have_them_in_their_place(tmp_path):
    with _client(tmp_path) as c:
        now = time.time()
        c.db.add_logs(1, [(now - 100, "second", "agent", "info"), (now - 200, "first", "agent", "info")])
        assert [x.rpartition(" ")[2] for x in c.get("/api/routers/1/logs.txt").text.splitlines()[1:]] == ["first", "second"]
        assert [r["line"] for r in c.get("/api/routers/1/logs").json()] == ["first", "second"]


def test_the_routers_clock(missed):
    db, hub, rt, rid, fill = missed
    now = int(time.time())
    # ten minutes slow: the lines are where they belong, a few seconds are only the time its answer took
    rt.status["clock_off"] = 600
    fill([_line(now - 1600)])
    assert [r["t"] for r in db.logs(rid)] == [now - 1000]
    # after a reboot: until its clock is set it writes an old time, and nothing is from the future
    rt.status.update(clock_off=1, uptime=300)
    boot = rt.checked - 300
    lines = [_line(now - 86400 * 3, "user.notice podkop-agent: boot"), _line(now - 200, "user.notice podkop-agent: set"),
             _line(now + 4000, "user.notice podkop-agent: ahead")]
    assert fill(lines)[-1]["count"] == 3
    rows = {r["line"].rpartition(" ")[2]: r["t"] for r in db.logs(rid)}
    assert rows["boot"] == boot and rows["set"] == now - 200 and now <= rows["ahead"] <= time.time()
    assert fill() == []                                                                   # none of them twice
    # lines older than the log is kept, lines without a time, a router that does not say its time zone
    rt.status["uptime"] = 40 * 86400
    assert fill([_line(now - 15 * 86400), "no time"]) == []
    rt.status["router"] = {}
    assert fill([_line(now - 5)]) == []


def test_it_waits_for_the_routers_status(missed):
    db, hub, rt, rid, fill = missed
    rt.online, rt.checked, rt.agent.lines = False, 0, [_line(int(time.time()) - 9)]

    async def go():
        hub._on_message(rt, {"type": "hello"})
        await asyncio.sleep(0.1)
        assert rt.wake.is_set() and rt.agent.calls == []         # the status is asked for now
        first = rt.fill_task
        hub._on_message(rt, {"type": "hello"})           # the stream started again: one fill
        await asyncio.sleep(0.1)
        assert first.cancelled()
        rt.online, rt.checked = True, time.time() + 5
        await rt.fill_task
    asyncio.run(go())
    assert rt.agent.calls == [("logs", "5000")] and len(db.logs(rid)) == 1


def test_a_router_that_was_deleted_or_does_not_answer(missed):
    db, hub, rt, rid, fill = missed
    line = _line(int(time.time()) - 9)

    async def deleted():
        hub.routers.pop(rid)
    assert fill([line], deleted) == [] and db.q("SELECT * FROM logs") == []
    hub.routers[rid] = rt
    rt.agent.during, rt.agent.lines = None, [line]

    async def away(*args, **kwargs):
        raise AgentError("unreachable", "cannot connect")
    rt.agent.call = away
    assert fill() == [] and db.logs(rid) == []

    async def go():                                      # removed while it waits: stopped with the router
        rt.online = False
        hub._on_message(rt, {"type": "hello"})
        await asyncio.sleep(0)
        task = rt.fill_task
        rt.agent.close = lambda: None
        await hub.remove_router(rid)
        await asyncio.sleep(0)
        assert task.cancelled()
    asyncio.run(go())
