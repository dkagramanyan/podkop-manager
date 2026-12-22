"""1.72.0, Logs: lines stored later move nothing, and a message for reading
does not blame the site or the server for a failure of DNS."""
import datetime as dt
import time

import pytest
from test_schedule import _hub
from test_v172_server import CFG, MORE, ONE, SB, SERVER

from podkop_manager import podkop


def test_missed_lines_move_nothing_and_tell_nobody(tmp_path):
    """The same failures count when they arrive live (else this test would say nothing)."""
    def run(name, live):
        (tmp_path / name).mkdir()
        db, hub, rt, rid = _hub(tmp_path / name)
        rt.config = {"config": CFG, "fingerprint": "fp"}
        rt.proxies = {"groups": [{"name": "main-out", "now": "main-urltest-out"}, {"name": "main-urltest-out", "now": "main-1-out"}]}
        did = []
        hub._server_error, seen = (lambda rt, obs, real=hub._server_error: (did.append("server"), real(rt, obs))), hub.observe
        hub.observe = lambda *a: (did.append("observe"), seen(*a))
        hub._notify = lambda *a: did.append("notify")
        hub.bad_burst = lambda *a: did.append("bad")
        hub._background = lambda rt, coro: (did.append(coro.__name__), coro.close())
        rt.status, rt.checked = {"uptime": 864000, "clock_off": 0, "router": {"utc_offset": "+0000"}}, time.time()
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%a %b %d %H:%M:%S %Y")
        lines = [stamp + SERVER.format(h, "main-1-out", h)[24:] for h in ("a.example.com", "b.example.com", "c.example.com", "d.example.com")]
        if live:
            for x in lines:
                hub._on_message(rt, {"type": "log", "line": x})
        else:
            lines.append(stamp + SB[24:] + "WARN[0000] outbound/urltest[main-urltest-out]: switched from outbound main-1-out to main-2-out")
            assert hub.store_missed(rt, lines) == 5
        assert len(db.logs(rid)) == len(lines)
        left = [db.q(f"SELECT * FROM {t}") for t in ("incidents", "observations", "events", "switches")]
        return did, left, rt.server_errors, rt.recent_bad

    assert run("missed", False) == ([], [[], [], [], []], {}, {})
    did, left, _, _ = run("live", True)
    assert did.count("observe") == 4 and {"server", "bad", "switch_server"} <= set(did) and left[0]


OPEN = SB + "ERROR[0000] [3 1ms] connection: open connection to a.example.com:443 using outbound/"
REFUSED = "dial tcp 192.0.2.53:853: connect: connection refused"
SELF = "DNS gave no address for the server itself"


@pytest.mark.parametrize("line,via,why", [
    # the DNS server refused, not the site
    (ONE.format("a.example.com").replace("context deadline exceeded", REFUSED), None, "no DNS answer (the connection was refused)"),
    (MORE.format(4, "a.example.com").replace("context deadline exceeded", REFUSED), None,
     "no DNS answer (the connection was refused) (4 more failed in 10s)"),
    (ONE.format("a.example.com").replace("context deadline exceeded", "unexpected EOF"), None, "no DNS answer (the connection was closed)"),
    (ONE.format("a.example.com").replace("context deadline exceeded", "something new"), None, "no DNS answer (something new)"),
    (OPEN + "direct[direct-out]: lookup a.example.com: " + REFUSED, "direct", "no DNS answer (the connection was refused)"),
    # the server's own name has no address: the site exists
    (OPEN + "vless[main-1-out]: lookup s1.example.net: NXDOMAIN", "main-1-out", SELF),
    (OPEN + "urltest[main-urltest-out]: outbound/vless[main-1-out]: lookup s1.example.net: context deadline exceeded", "main-1-out", SELF),
    (OPEN + "vless[main-1-out]: dial tcp: lookup s1.example.net on 192.0.2.53:53: no such host", "main-1-out", SELF),
    (OPEN + "vless[main-1-out]: lookup a.example.com: NXDOMAIN", "main-1-out", "there is no such site name"),
    # the reason is what follows the last outbound
    (OPEN + "urltest[main-urltest-out]: outbound/vless[main-1-out]: something new", "main-1-out", "something new"),
])
def test_a_dns_failure_is_not_the_sites(line, via, why):
    s = podkop.short_log(podkop.parse_log(line))
    assert (s["what"].removesuffix(":443"), s["via"], s["why"]) == ("a.example.com", via, why)
