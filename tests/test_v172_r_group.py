"""1.72.0, Logs: which problem a line belongs to (review of the grouping)."""
import copy
import time

import pytest
import test_web
from test_v172_server import CFG, DOWN, NO_IF, OFF, PAUSED, SERVER, SITE, VPN_OPEN, T, _client, _problems


@pytest.mark.parametrize("reason,cause", [
    ("read udp 192.0.2.1:5->192.0.2.2:53: read: connection refused", "the connection was refused"),
    ("read tcp 192.0.2.1:5->192.0.2.2:853: read: connection reset by peer", "the connection was reset"),
    ("dial UDP connection: dial udp 192.0.2.2:53: connect: network is unreachable", "the network could not be reached"),
    ("EOF", "the connection was closed"),
])
def test_a_dns_server_that_refuses_is_not_the_site(reason, cause):
    """The site's name was looked up first: no connection to the site (or the server) was tried."""
    line = SITE.format(1, "a.example.com", 443, "vpn_1", "lookup a.example.com: " + reason)
    server = SERVER.format("a.example.com", "main-1-out", "a.example.com").replace("context deadline exceeded", "lookup s1.example.com: " + reason)
    assert [p["title"] for p in _problems([line, server])] == [
        f"Sites of rule vpn_1 do not open: no DNS answer ({cause})", f"Connections through server City 1 of rule main fail: no DNS answer ({cause})"]


def test_the_dns_server_behind_a_vpn_that_is_off_is_the_vpns_problem():
    down = "dial UDP connection: dial udp 192.0.2.60:53: " + NO_IF
    lines = [VPN_OPEN.format("a.example.com"), DOWN.replace("dns-server", "vpn_1-domain-resolver").replace("timeout", down),
             PAUSED.replace("dns-server", "vpn_1-domain-resolver").replace("context deadline exceeded", down)]
    (p,) = _problems(lines, [(T - 900, *OFF)])
    assert (p["title"], p["count"], p["key"]) == ("The VPN is switched off", 3, "vpn|vpn_1")


def test_an_end_that_is_still_to_come_ends_no_problem(tmp_path):
    """A time range up to the end of today: what fails now goes on."""
    with _client(tmp_path) as c:
        now = time.time()
        c.db.add_event(1, "vpn", {"enabled": True}, t=now - 9000)
        c.db.add_log(1, VPN_OPEN.format("a.example.com"), "sing-box", "error")
        d = c.get(f"/api/routers/1/logs/problems?since={now - 3600}&until={now + 7200}").json()
        assert [(p["title"], p["active"]) for p in d["problems"]] == [("The VPN is not connected", True)] and d["until"] == now + 7200


def test_the_newest_problem_has_its_lines_among_very_many(tmp_path):
    """Problems come from the newest 100000 lines, so their lines do too, also without an end."""
    direct = SITE.format(1, "b.example.com", 443, "direct", "i/o timeout")
    with _client(tmp_path) as c:
        t = time.time() - 600
        c.db.add_logs(1, [(t + i / 1000, VPN_OPEN.format("a.example.com"), "sing-box", "error") for i in range(100_000)] + [(t + 500, direct, "sing-box", "error")])
        found = {p["title"]: p["key"] for p in c.get("/api/routers/1/logs/problems").json()["problems"]}
        rows = c.get("/api/routers/1/logs", params={"problem": found["Sites opened directly do not answer"], "since": t - 60}).json()
        assert [r["line"] for r in rows] == [direct]


def test_a_server_that_was_replaced_is_not_said_of_its_successor(tmp_path, monkeypatch):
    """The self-heal puts another server in the place (the tag) of the one that failed."""
    now = time.time()
    line = SERVER.format("a.example.com", "main-1-out", "a.example.com")
    new = copy.deepcopy(CFG)
    new["sections"][2]["options"]["urltest_proxy_links"] = ["vless://u@s3.example.com:443#City 3", "vless://u@s1.example.com:443#City 1"]
    monkeypatch.setattr(test_web.FakeRouter, "config", {"config": new, "fingerprint": "fp"}, raising=False)
    with _client(tmp_path) as c:
        def fail(t, text=line):
            c.db.add_logs(1, [(t, text, "sing-box", "error")])

        def change(t, config, state="applied"):
            c.db.update_version(c.db.add_version(1, config, [], "", "fp"), t=t, state=state,
                                details={"started": "2026-12-22T10:00:00Z", "finished": "2026-12-22T10:00:40Z"})

        def titles():
            return sorted(p["title"] for p in c.get("/api/routers/1/logs/problems").json()["problems"])

        fail(now - 1990)
        assert titles() == ["Server City 3 of rule main does not answer"]             # no change known: the settings of now
        change(now - 90000, CFG)
        change(now - 2000, new)                                                       # (it took 40 s)
        change(now - 1995, new, "reverted")
        assert titles() == ["Server City 1 of rule main does not answer"]
        fail(now - 60, line.replace("main-1-out", "main-2-out"))                      # the same server in its new place
        assert titles() == [f"Server City 1 of rule main does not answer (main-{i}-out)" for i in (1, 2)]
        fail(now - 50)
        assert titles() == ["Server City 1 of rule main does not answer", "Server City 3 of rule main does not answer"]
        c.db.x("DELETE FROM versions WHERE t < ?", now - 80000)
        c.db.x("DELETE FROM logs WHERE t > ?", now - 100)
        assert titles() == ["Server main-1-out of rule main does not answer"]         # which one is not known
