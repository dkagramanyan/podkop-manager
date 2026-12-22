"""Site checks (agent 0.35.0, manager 0.53.0): the router opens a few sites of
each proxy and VPN rule the way a LAN device does, and a rule is green only
while they answer."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from podkop_manager import sites

AGENT = Path(__file__).resolve().parents[1] / "router/podkop-agent"


def _code():
    return subprocess.run(["sed", "-n", "/^# site_try <domain>/,/^# devices: what is on the LAN/p", str(AGENT)],
                          capture_output=True, text=True, check=True).stdout


# nslookup: *.fake -> podkop's address, real.example -> a real one, none.example -> nothing;
# curl: fails for down.*, fails once for flaky.* (a file marks the first try)
STUBS = r'''
RUN="$1/run"; D="$1"; mkdir -p "$RUN"; TAB=$(printf '\t')
reply() { printf '%s\n' "$1"; exit 0; }
fail() { echo "$1: $2" >&2; exit 1; }
flock() { [ ! -f "$D/applying" ]; }
nft() { [ "$*" = "get element inet PodkopTable podkop_subnets { 93.184.215.15 }" ]; }
sleep() { :; }
nslookup() {
  case "$2" in
    none.example) printf 'Server: 127.0.0.1\n\n** server can'"'"'t find none.example\n' ;;
    sub.example) printf 'Server: 127.0.0.1\nAddress: 127.0.0.1:53\n\nName: sub.example\nAddress: 93.184.215.15\n' ;;
    real.example) printf 'Server: 127.0.0.1\nAddress: 127.0.0.1:53\n\nName: real.example\nAddress: 93.184.215.14\n' ;;
    *) printf 'Server: 127.0.0.1\nAddress: 127.0.0.1:53\n\nName: %s\nAddress: 198.18.0.7\n' "$2" ;;
  esac
}
curl() {
  for a; do h=$a; done; h=${h#https://}; h=${h%/}
  echo "$h" >> "$D/requests"
  case "$h" in
    down.*) return 28 ;;
    flaky.*) [ -f "$D/flaky" ] || { : > "$D/flaky"; return 56; } ;;
  esac
  printf '403\t0.42'
}
'''


def _sh(tmp_path, stdin):
    return subprocess.run(["sh", "-c", STUBS + _code() + "cmd_site_check", "sh", str(tmp_path)], input=stdin,
                          capture_output=True, text=True, timeout=60, env=os.environ)


def test_agent_checks_each_site_through_the_routers_dns(tmp_path):
    names = ["ok.fake", "down.fake", "flaky.fake", "real.example", "sub.example", "none.example", "bad name", "-x", "ok.fake"]
    r = _sh(tmp_path, json.dumps({"domains": names}))
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok.fake"] == {"ip": "198.18.0.7", "exit": 0, "code": 403, "seconds": 0.42, "subnet": False}
    assert out["down.fake"]["exit"] == 28
    assert out["flaky.fake"]["exit"] == 0            # tried again after one failure
    assert out["real.example"]["ip"] == "93.184.215.14" and out["real.example"]["subnet"] is False
    assert out["sub.example"]["subnet"] is True       # a real address podkop takes by its subnet lists
    assert out["none.example"] == {"ip": "", "exit": 6, "code": 0, "seconds": 0, "subnet": False}
    assert "bad name" not in out and "bad" not in out and "-x" not in out    # names only, never an option
    reqs = (tmp_path / "requests").read_text().split()
    assert reqs.count("ok.fake") == 1 and reqs.count("down.fake") == 2
    assert not list((tmp_path / "run").iterdir())    # nothing left in RAM


def test_agent_refuses_during_an_apply_and_bad_requests(tmp_path):
    (tmp_path / "applying").write_text("")
    r = _sh(tmp_path, json.dumps({"domains": ["ok.fake"]}))
    assert r.returncode == 1 and "busy" in r.stderr
    r = _sh(tmp_path, json.dumps({"domains": "ok.fake"}))
    assert r.returncode == 1 and "bad_request" in r.stderr
    r = _sh(tmp_path, json.dumps({"domains": [f"s{i}.fake" for i in range(65)]}))
    assert r.returncode == 1 and "bad_request" in r.stderr


def test_agent_lists_the_command():
    text = AGENT.read_text()
    assert "site-check)    cmd_site_check ;;" in text
    assert text.count('"server-watch","site-check","server-switch","server-hold","lists","load"]') == 2      # (needs reliability.sh's Clash API calls)
    assert text.count('"server-watch","site-check","lists","load"]') == 1
    assert "server-switch) cmd_server_switch" in text


CONFIG = {"sections": [
    {"name": "settings", "type": "settings", "options": {}},
    {"name": "main", "type": "section", "options": {"connection_type": "proxy", "community_lists": ["russia_inside"],
                                                    "user_domains": ["chatgpt.com"]}},
    {"name": "chatgpt", "type": "section", "options": {"connection_type": "proxy",
                                                       "user_domains_text": "chatgpt.com\n# comment\nopenai.com, *.oaistatic.com 10.0.0.0/8"}},
    {"name": "youtube", "type": "section", "options": {"connection_type": "proxy", "community_lists": "youtube"}},
    {"name": "netflix", "type": "section", "options": {"connection_type": "proxy",
                                                       "user_domains": ["netflix.com", "www.netflix.com", "a.nflxso.net", "fast.com"]}},
    {"name": "vpn_1", "type": "section", "options": {"connection_type": "vpn", "interface": "pkvpn", "user_domains": "git.corp.example"}},
    {"name": "banks", "type": "section", "options": {"connection_type": "exclusion", "user_domains": ["bank.example"]}},
    {"name": "subnets", "type": "section", "options": {"connection_type": "proxy", "user_subnets": ["1.2.3.0/24"]}},
]}


def test_picks_take_the_rules_own_sites_first():
    p = sites.picks(CONFIG, {})
    assert set(p) == {"main", "chatgpt", "youtube", "netflix", "vpn_1", "subnets"}     # proxy and VPN rules only
    assert p["main"] == {"domains": ["chatgpt.com"], "auto": True}       # its many-service list has no site
    # chatgpt.com is caught by main first; the comment and the subnet are no sites
    assert p["chatgpt"]["domains"] == ["openai.com"]
    assert p["youtube"]["domains"] == ["www.youtube.com"]
    assert p["netflix"]["domains"] == ["www.netflix.com"]     # a well-known site, one only
    assert p["vpn_1"]["domains"] == ["git.corp.example"]
    assert p["subnets"]["domains"] == []
    p = sites.picks(CONFIG, {"netflix": ["www.netflix.com"], "subnets": ["one.example"]})
    assert p["netflix"] == {"domains": ["www.netflix.com"], "auto": False}
    assert p["subnets"]["domains"] == ["one.example"]


def test_verdicts():
    ok = {"ip": "198.18.0.1", "exit": 0, "code": 403, "seconds": 0.4}
    assert sites.verdict(["a.com"], {"a.com": ok})["state"] == "ok"      # a 403 is the site answering
    v = sites.verdict(["a.com", "b.com"], {"a.com": ok, "b.com": dict(ok, exit=28, code=0)})
    assert v["state"] == "warn" and "b.com: no answer in 10 s" in v["text"]
    v = sites.verdict(["a.com"], {"a.com": dict(ok, ip="93.184.215.14")})
    assert v["state"] == "bad" and "goes around podkop" in v["text"]
    assert sites.verdict(["a.com"], {"a.com": dict(ok, ip="93.184.215.14", subnet=True)})["state"] == "ok"
    assert sites.verdict(["a.com"], {})["state"] == "none"                # no answer for it: not checked
    assert sites.verdict(["a.com", "b.com"], {"a.com": ok})["state"] == "ok"
    assert sites.verdict([], {})["state"] == "none"
    assert sites.verdict(["a.com"], {"a.com": dict(ok, ip="", exit=6)})["text"].startswith("a.com: no address")


def test_candidates_prefer_websites_over_cdn_names():
    own = ["akamaihd.net", "cdn.fbsbx.example", "atmeta.com", "instagram.com", "facebook.com"]
    assert sites.candidates(own)[:3] == ["www.instagram.com", "www.facebook.com", "akamaihd.net"]
    assert sites.candidates(["humb.apple.com", "rum.x.example", "chatgpt.com"])[0] == "chatgpt.com"
    assert sites.candidates(["static.cloudflareinsights.com", "eesti.ee", "www.emta.ee"])[:2] == ["eesti.ee", "www.emta.ee"]
    cfg = {"sections": [{"name": "bank", "type": "section", "options": {
        "connection_type": "proxy", "user_domains_text": "ameria.am\nameriabank.am"}}]}
    assert sites.picks(cfg, {})["bank"]["domains"] == ["ameria.am"]
    assert sites.picks(cfg, {}, {"bank": {"ameria.am"}})["bank"]["domains"] == ["ameriabank.am"]
    # nothing left: the skipped one again rather than nothing
    assert sites.picks(cfg, {}, {"bank": {"ameria.am", "ameriabank.am"}})["bank"]["domains"] == ["ameria.am"]


def test_blame_puts_a_lone_failure_on_the_site():
    ok = {"ip": "198.18.0.1", "exit": 0, "code": 200, "seconds": 0.3}
    slow = dict(ok, exit=28, code=0)
    rules = {"google": sites.verdict(["0emm.com"], {"0emm.com": slow}),
             "github": sites.verdict(["github.com"], {"github.com": ok}),
             "yt": sites.verdict(["www.youtube.com"], {"www.youtube.com": slow}),
             "corp": sites.verdict(["corp.example"], {"corp.example": dict(ok, exit=35, code=0)}),
             "corp2": sites.verdict(["c2.example"], {"c2.example": slow})}
    out = sites.blame(rules, {"google": "main-3-out", "github": "main-3-out", "yt": "youtube-1-out"}, {"corp", "corp2"})
    assert out["google"]["state"] == "none" and "the site itself" in out["google"]["text"]
    assert not out["google"]["sites"]["0emm.com"]["server"]
    assert out["yt"]["state"] == "bad"           # alone on its server: maybe the server
    assert out["corp"]["state"] == "none"        # a TLS answer through the VPN tunnel
    assert out["corp2"]["state"] == "bad"        # a timeout through the tunnel: maybe the tunnel
    # a certificate for other names is the site, wherever it is
    assert sites.verdict(["a.com"], {"a.com": dict(ok, exit=60, code=0)})["state"] == "none"


def test_an_auto_site_that_fails_alone_twice_is_replaced(tmp_path):
    from test_heal import _hub
    cfg = {"sections": [
        {"name": "google", "type": "section", "options": {"connection_type": "proxy", "user_domains_text": "0emm.com\n1e100.net"}},
        {"name": "github", "type": "section", "options": {"connection_type": "proxy", "user_domains_text": "github.com"}}]}
    db, hub, rt, rid = _hub(tmp_path, cfg)
    ok = {"ip": "198.18.0.1", "exit": 0, "code": 200, "seconds": 0.3}

    class A:
        calls = []

        async def call(self, name, *args, payload=None, timeout=60):
            self.calls.append(payload["domains"])
            return {d: (dict(ok, exit=35, code=0) if d == "0emm.com" else ok) for d in payload["domains"]}
    rt.agent, rt.online = A(), True
    rt.config, rt.checked = {"config": cfg, "fingerprint": "fp"}, 9e18
    rt.status = {"fingerprint": "fp", "agent": {"capabilities": ["site-check"]}}
    rt.proxies = {"groups": [{"name": "google-out", "now": "main-3-out"}, {"name": "github-out", "now": "main-3-out"}]}
    hub.publish = lambda m: None
    for _ in range(3):
        asyncio.run(hub.check_sites(rt, sites.DEFAULTS))
    assert [c[0] for c in A.calls] == ["0emm.com", "0emm.com", "1e100.net"]
    assert rt.sites["rules"]["google"]["state"] == "ok" and not rt.site_fails.get("google")


def test_settings():
    assert sites.settings({}) == sites.DEFAULTS
    s = sites.settings({"enabled": False, "interval": 300, "domains": {"main": [" WWW.Example.com ", "www.example.com"]}})
    assert s["domains"] == {"main": ["www.example.com"]} and s["interval"] == 300
    for bad in ({"interval": 45}, {"interval": True}, {"enabled": 1}, {"other": 1}, {"domains": {"main": ["a b"]}},
                {"domains": {"main": ["https://x.com/"]}}, {"domains": {"bad-name": ["x.com"]}},
                {"domains": {"main": ["a.com", "b.com", "c.com", "d.com"]}}):
        with pytest.raises(ValueError):
            sites.settings(bad)


# --- the manager's side -------------------------------------------------------------------

import asyncio  # noqa: E402


class SiteAgent:
    def __init__(self):
        self.calls = []

    async def call(self, name, *args, payload=None, timeout=60):
        assert name == "site-check"
        self.calls.append(payload["domains"])
        ok = {"ip": "198.18.0.1", "exit": 0, "code": 200, "seconds": 0.3}
        assert len(payload["domains"]) <= 64
        return {"www.youtube.com": ok, "openai.com": dict(ok, exit=28, code=0), "oaistatic.com": ok,
                "chatgpt.com": dict(ok, ip="104.18.32.47"), "s70.example": ok}


def test_hub_checks_each_rules_sites_and_old_agents_stay_unchecked(tmp_path):
    from test_heal import _hub
    db, hub, rt, rid = _hub(tmp_path, CONFIG)
    rt.agent, rt.online = SiteAgent(), True
    rt.config, rt.checked = {"config": CONFIG, "fingerprint": "fp"}, 9e18
    rt.status = {"fingerprint": "fp", "agent": {"capabilities": ["site-check"]}}
    hub.publish = lambda m: None
    many = dict(sites.DEFAULTS, domains={"chatgpt": ["openai.com", "oaistatic.com"],
                                         "subnets": [f"s{i}.example" for i in (68, 69, 70)]})
    many["domains"].update({f"r{i}": [f"s{3 * i + j}.example" for j in range(3)] for i in range(22)})
    cfg = {"sections": CONFIG["sections"] + [{"name": f"r{i}", "type": "section", "options": {"connection_type": "proxy"}} for i in range(22)]}
    rt.config = {"config": cfg, "fingerprint": "fp"}
    asyncio.run(hub.check_sites(rt, many))
    sent = [d for call in rt.agent.calls for d in call]
    assert len(rt.agent.calls) == 2 and len(sent) == len(set(sent)) == 75     # 64 a call, each site once
    rules = rt.sites["rules"]
    assert rules["youtube"]["state"] == "ok"
    # oaistatic.com opened through the same server: openai.com failed by itself
    assert rules["chatgpt"]["state"] == "ok" and rules["chatgpt"]["sites"]["openai.com"]["site"]
    assert rules["r1"]["state"] == "none"            # (this agent answers for none of its sites)
    assert rules["main"]["state"] == "bad" and "goes around podkop" in rules["main"]["text"]
    assert rules["subnets"]["state"] == "ok"          # s70 answered; s68, s69 had no answer
    assert rt.sites["interval"] == 60 and "sites" in rt.snapshot()
    rt.status["agent"]["capabilities"] = []
    asyncio.run(hub.check_sites(rt, sites.DEFAULTS))
    assert rt.sites == {"unsupported": True} and len(rt.agent.calls) == 2


def test_site_check_settings_api(tmp_path, monkeypatch):
    from test_web import H, FakeHub, FakeRouter, client
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        rt = FakeRouter()
        rt.config, rt.sites, rt.site_wake = {"config": CONFIG, "fingerprint": "fp"}, {}, asyncio.Event()
        rt.status = {"agent": {"capabilities": ["site-check"]}}
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        monkeypatch.setattr(FakeHub, "cached_config", lambda self, r: rt.config, raising=False)
        r = c.put("/api/routers/1/site-checks", headers=H, json={"interval": 120, "domains": {"subnets": ["one.example"]}})
        assert r.status_code == 200, r.text
        assert rt.site_wake.is_set()
        got = c.get("/api/routers/1/site-checks", headers=H).json()
        assert got["supported"] and got["settings"]["interval"] == 120
        assert got["rules"]["subnets"] == {"domains": ["one.example"], "auto": False}
        assert got["auto"]["subnets"]["domains"] == []
        assert c.put("/api/routers/1/site-checks", headers=H, json={"interval": 7}).status_code == 400
        r = c.put("/api/routers/1/site-checks", headers=H, json={"enabled": False})
        assert r.status_code == 200 and rt.sites == {"off": True}


# --- moving a rule to another of its servers (agent server-switch) -------------------------

def _switch_code():
    return subprocess.run(["sed", "-n", "/^# --- a rule's sites fail through its server/,/^# --- watched servers/p", str(AGENT)],
                          capture_output=True, text=True, check=True).stdout


# a main rule with three servers; delay.<tag> holds the ms a server opens the site in (none: it does not)
SWITCH_STUBS = r'''
RUN="$1/run"; ETC="$1/etc"; D="$1"; mkdir -p "$RUN" "$ETC"; TAB=$(printf '\t')
reply() { printf '%s\n' "$1"; exit 0; }
fail() { echo "$1: $2" >&2; exit 1; }
event() { echo "$1 $2" >> "$D/events"; }
logger() { :; }
flock() { [ "$1" = 6 ] || [ ! -f "$D/applying" ]; }
uci() { echo "$D/sb.json"; }
config_json() { echo '{"sections": [{"name": "main", "options": {"proxy_config_type": "urltest"}}, {"name": "one", "options": {"proxy_config_type": "url"}}]}'; }
proxies() { cat "$D/proxies.json"; }
clash_get() { t=${1#/proxies/}; t=${t%/delay}; [ -f "$D/delay.$t" ] && echo "{\"delay\": $(cat "$D/delay.$t")}" || echo '{"message": "timeout"}'; }
select_server() { echo "$1 $2" >> "$D/selected"; jq --arg g "$1-out" --arg t "$2" '.proxies[$g].now = $t' "$D/proxies.json" > "$D/p.t" && mv "$D/p.t" "$D/proxies.json"; }
'''

SB = {"outbounds": [{"tag": "main-urltest-out", "type": "urltest", "outbounds": ["main-1-out", "main-2-out", "main-3-out"]}]}
PROXIES = {"proxies": {"main-out": {"now": "main-urltest-out", "all": ["main-urltest-out", "main-1-out", "main-2-out", "main-3-out"]},
                       "main-urltest-out": {"now": "main-3-out"}}}


def _switch(tmp_path, body, stdin=""):
    if not (tmp_path / "sb.json").exists():
        (tmp_path / "sb.json").write_text(json.dumps(SB))
        (tmp_path / "proxies.json").write_text(json.dumps(PROXIES))
    return subprocess.run(["sh", "-c", SWITCH_STUBS + _switch_code() + body, "sh", str(tmp_path)], input=stdin,
                          capture_output=True, text=True, timeout=30)


def test_agent_moves_the_rule_to_the_fastest_server_that_opens_the_site(tmp_path):
    (tmp_path / "delay.main-1-out").write_text("400")
    (tmp_path / "delay.main-2-out").write_text("250")          # main-3-out, the one it uses, does not open it
    r = _switch(tmp_path, 'cmd_server_switch main', json.dumps({"url": "https://chatgpt.com/", "lease": 600}))
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out == {"section": "main", "from": "main-3-out", "to": "main-2-out", "switched": True,
                   "results": {"main-1-out": 400, "main-2-out": 250, "main-3-out": 0}}
    assert (tmp_path / "selected").read_text() == "main main-2-out\n"
    s, t, until, frm, site = (tmp_path / "run/swap").read_text().strip().split("\t")
    assert (s, t, frm, site) == ("main", "main-2-out", "main-3-out", "chatgpt.com") and int(until) > 0
    ev = (tmp_path / "events").read_text()
    assert ev.startswith("server_switched ") and '"to":"main-2-out"' in ev and '"lease":600' in ev
    # status shows it; the kill switch's own round leaves it there
    assert json.loads(_switch(tmp_path, 'swaps_json').stdout)[0]["server"] == "main-2-out"
    assert _switch(tmp_path, 'swap_active main').returncode == 0 and _switch(tmp_path, 'swap_active other').returncode == 1
    # back to podkop's own choice when asked
    r = _switch(tmp_path, 'cmd_server_switch main auto')
    assert json.loads(r.stdout)["to"] == "auto"
    assert (tmp_path / "selected").read_text().splitlines()[-1] == "main main-urltest-out"
    assert not (tmp_path / "run/swap").exists() and '"reason":"asked"' in (tmp_path / "events").read_text()


def test_agent_does_not_move_a_rule_whose_server_works_or_when_none_does(tmp_path):
    r = _switch(tmp_path, 'cmd_server_switch main', json.dumps({"url": "https://chatgpt.com/"}))
    assert json.loads(r.stdout)["switched"] is False and "none of its servers" in r.stdout
    (tmp_path / "delay.main-3-out").write_text("900")
    (tmp_path / "delay.main-1-out").write_text("100")
    r = _switch(tmp_path, 'cmd_server_switch main', json.dumps({"url": "https://chatgpt.com/"}))
    assert json.loads(r.stdout)["reason"] == "its server opens the site now"
    assert not (tmp_path / "selected").exists() and not (tmp_path / "run/swap").exists()


def test_agent_refuses(tmp_path):
    ok = json.dumps({"url": "https://chatgpt.com/"})
    for body, stdin, code in (("cmd_server_switch one", ok, "bad_request"), ("cmd_server_switch 'a b'", ok, "bad_request"),
                              ("cmd_server_switch main", json.dumps({"url": "http://x.com/"}), "bad_request"),
                              ("cmd_server_switch main", json.dumps({"url": "https://x.com/$(reboot)"}), "bad_request"),
                              ("cmd_server_switch main", json.dumps({"url": "https://x.com/", "lease": 9}), "bad_request")):
        r = _switch(tmp_path, body, stdin)
        assert r.returncode == 1 and r.stderr.startswith(code), (body, stdin, r.stderr)
    (tmp_path / "etc/pins").write_text("main\tabc\n")
    assert _switch(tmp_path, "cmd_server_switch main", ok).stderr.startswith("pinned")
    (tmp_path / "etc/pins").unlink()
    # the provider's line is down: nothing is tested
    r = _switch(tmp_path, "heal_wan() { return 1; }; cmd_server_switch main", ok)
    assert r.stderr.startswith("wan_down") and not (tmp_path / "selected").exists()
    (tmp_path / "applying").write_text("")
    assert _switch(tmp_path, "cmd_server_switch main", ok).stderr.startswith("busy")


def test_daemon_ends_a_lease_and_forgets_a_moved_selector(tmp_path):
    (tmp_path / "delay.main-1-out").write_text("100")
    _switch(tmp_path, 'cmd_server_switch main', json.dumps({"url": "https://chatgpt.com/", "lease": 60}))
    assert _switch(tmp_path, 'swap_round').returncode == 0
    assert (tmp_path / "run/swap").exists()                    # its time has not come
    lines = (tmp_path / "run/swap").read_text().split("\t")
    lines[2] = "1"
    (tmp_path / "run/swap").write_text("\t".join(lines))
    _switch(tmp_path, 'swap_round')
    assert (tmp_path / "selected").read_text().splitlines()[-1] == "main main-urltest-out"
    assert not (tmp_path / "run/swap").exists() and '"reason":"time"' in (tmp_path / "events").read_text()
    # a reload put the selector back on its default: the record goes, nothing is switched
    _switch(tmp_path, 'cmd_server_switch main', json.dumps({"url": "https://chatgpt.com/"}))
    p = json.loads((tmp_path / "proxies.json").read_text())
    p["proxies"]["main-out"]["now"] = "main-urltest-out"
    (tmp_path / "proxies.json").write_text(json.dumps(p))
    n = len((tmp_path / "selected").read_text().splitlines())
    _switch(tmp_path, 'swap_round')
    assert not (tmp_path / "run/swap").exists() and '"reason":"replaced"' in (tmp_path / "events").read_text()
    assert len((tmp_path / "selected").read_text().splitlines()) == n


def test_the_kill_switch_round_leaves_a_switched_rule_alone():
    text = (Path(__file__).resolve().parents[1] / "router/reliability.sh").read_text()
    assert 'case "$_sw" in *-strict-out) ;; *) ! swap_active "$_ss" || continue ;; esac' in text
    assert "      swap_round\n" in AGENT.read_text()


class SwitchAgent:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def call(self, name, *args, payload=None, timeout=60):
        self.calls.append((name, args, payload))
        if name == "site-check":
            return {d: self.answer for d in payload["domains"]}
        if name == "server-switch":
            return {"section": args[0], "switched": True, "from": "main-3-out", "to": "main-1-out"}
        raise AssertionError(name)


URLTEST = {"sections": [{"name": "main", "type": "section", "options": {
    "connection_type": "proxy", "proxy_config_type": "urltest", "user_domains": ["chatgpt.com"]}}]}


def _switch_hub(tmp_path, answer):
    from test_heal import _hub
    db, hub, rt, rid = _hub(tmp_path, URLTEST)
    rt.agent, rt.online = SwitchAgent(answer), True
    rt.config, rt.checked = {"config": URLTEST, "fingerprint": "fp"}, 9e18
    rt.status = {"fingerprint": "fp", "agent": {"capabilities": ["site-check", "server-switch"]}}
    rt.proxies = {"groups": [{"name": "main-out", "now": "main-urltest-out"}, {"name": "main-urltest-out", "now": "main-3-out"}]}
    hub.publish = lambda m: None
    return db, hub, rt


def test_two_failed_site_checks_move_the_rule_once(tmp_path):
    db, hub, rt = _switch_hub(tmp_path, {"ip": "198.18.0.1", "exit": 28, "code": 0, "seconds": 10})

    async def go():
        for _ in range(4):
            await hub.check_sites(rt, sites.DEFAULTS)
            await asyncio.sleep(0)              # the switch runs in the background
    asyncio.run(go())
    switches = [c for c in rt.agent.calls if c[0] == "server-switch"]
    # the 2nd failed check asks; the 3rd and 4th wait for SWITCH_PAUSE
    assert switches == [("server-switch", ("main",), {"url": "https://chatgpt.com/", "lease": sites.SWITCH_LEASE})]
    # switched off: no move
    (tmp_path / "off").mkdir()
    db2, hub2, rt2 = _switch_hub(tmp_path / "off", {"ip": "198.18.0.1", "exit": 28, "code": 0, "seconds": 10})
    asyncio.run(hub2.check_sites(rt2, dict(sites.DEFAULTS, auto_switch=False)))
    asyncio.run(hub2.check_sites(rt2, dict(sites.DEFAULTS, auto_switch=False)))
    assert not [c for c in rt2.agent.calls if c[0] == "server-switch"]


def test_no_move_when_every_rule_fails_or_the_dns_is_at_fault(tmp_path):
    two = {"sections": URLTEST["sections"] + [{"name": "yt", "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "urltest", "community_lists": ["youtube"]}}]}
    for answer in ({"ip": "198.18.0.1", "exit": 28, "code": 0, "seconds": 10},     # every rule: the line, not a server
                   {"ip": "93.184.215.14", "exit": 0, "code": 200, "seconds": 0.1}):  # around podkop: no server helps
        (tmp_path / answer["ip"]).mkdir()
        db, hub, rt = _switch_hub(tmp_path / answer["ip"], answer)
        rt.config = {"config": two, "fingerprint": "fp"}

        async def go():
            for _ in range(3):
                await hub.check_sites(rt, sites.DEFAULTS)
                await asyncio.sleep(0)
        asyncio.run(go())
        assert not [c for c in rt.agent.calls if c[0] == "server-switch"], answer


def test_a_try_in_which_no_server_opens_the_site_waits_longer(tmp_path):
    db, hub, rt = _switch_hub(tmp_path, {})

    async def none(name, *args, payload=None, timeout=60):
        return {"section": args[0], "switched": False, "reason": "none of its servers opens the site"}
    rt.agent.call = none
    import time as t
    asyncio.run(hub.switch_server(rt, "main", "chatgpt.com", "test"))
    assert rt.switch_after["main"] > t.time() + sites.NONE_PAUSE - 60


def test_timeouts_of_the_current_server_in_the_log_move_the_rule(tmp_path):
    db, hub, rt = _switch_hub(tmp_path, {})
    line = ("[1 15.0s] connection: open connection to i.instagram.com:443 using outbound/urltest[main-urltest-out]: "
            "outbound/vless[{tag}]: context deadline exceeded | request destination=i.instagram.com:443 outbound=main-urltest-out")

    async def go(tag, n):
        from podkop_manager import reliability
        for _ in range(n):
            hub._server_error(rt, reliability.log_observation(line.format(tag=tag)))
        await asyncio.sleep(0)
    asyncio.run(go("main-1-out", 5))                # not the server it uses now
    asyncio.run(go("main-3-out", 4))                # one site only: that site's fault, maybe
    assert not rt.agent.calls
    line = line.replace("i.instagram.com", "play.google.com")
    asyncio.run(go("main-3-out", 1))                # a 2nd destination in 5 minutes
    assert rt.agent.calls == [("server-switch", ("main",), {"url": "https://play.google.com/", "lease": sites.SWITCH_LEASE})]


def test_back_to_automatic_ends_a_switch(tmp_path, monkeypatch):
    from test_web import H, FakeHub, FakeRouter, client

    class A:
        calls = []

        async def call(self, name, *args, **kw):
            self.calls.append((name, args))
            return {}
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        rt = FakeRouter()
        rt.agent, rt.status = A(), {"switched": [{"section": "main", "server": "main-1-out"}]}
        rt.wake = asyncio.Event()
        monkeypatch.setattr(FakeHub, "get", lambda self, rid: rt)
        assert c.post("/api/routers/1/pin", headers=H, json={"section": "main", "server": "auto"}).status_code == 200
        assert c.post("/api/routers/1/pin", headers=H, json={"section": "yt", "server": "auto"}).status_code == 200
        assert A.calls == [("server-switch", ("main", "auto")), ("pin", ("yt", "auto"))]


def test_udp_failures_alone_move_the_rule_and_keep_the_server_out(tmp_path):
    db, hub, rt = _switch_hub(tmp_path, {})
    line = ("[1 13.0s] connection: listen packet connection using  using outbound/urltest[main-urltest-out]: "
            "outbound/vless[main-3-out]: context deadline exceeded | request outbound=main-urltest-out")
    from podkop_manager import podkop, reliability
    rt.config = {"config": {"sections": URLTEST["sections"]}, "fingerprint": "fp"}

    async def go(n):
        for _ in range(n):
            hub._server_error(rt, reliability.log_observation(line))
        await asyncio.sleep(0)
    asyncio.run(go(2))
    assert not rt.agent.calls
    asyncio.run(go(1))              # 3 UDP failures in 5 minutes: the server, though no site is named
    assert [c[0] for c in rt.agent.calls] == ["server-switch"]
    cfg = {"sections": [dict(URLTEST["sections"][0], options=dict(URLTEST["sections"][0]["options"],
           urltest_proxy_links=["vless://a@one.example:443#One", "vless://b@two.example:443#Two", "vless://c@three.example:443#Three"]))]}
    rt.config = {"config": cfg, "fingerprint": "fp"}
    assert set(podkop.tag_links(cfg)) >= {"main-3-out"}
    assert hub._avoid_tags(rt, "main") == ["main-3-out"]      # not chosen again for a while



def test_a_rule_whose_servers_keep_failing_is_reported_once(tmp_path, monkeypatch):
    import time as t
    db, hub, rt = _switch_hub(tmp_path, {})
    cfg = {"sections": [dict(URLTEST["sections"][0], options=dict(URLTEST["sections"][0]["options"],
           urltest_proxy_links=["vless://a@one.example:443#One", "vless://b@two.example:443#Two"]))]}
    rt.config = {"config": cfg, "fingerprint": "fp"}
    events = []
    hub._event = lambda rt, e, d: events.append((e, d))
    now = [1_000_000.0]
    monkeypatch.setattr(t, "time", lambda: now[0])
    for i in range(4):
        hub._degraded(rt, f"main-{1 + i % 2}-out", now[0])
        now[0] += 300
    assert [e for e, _ in events] == ["group_degraded"]          # the 3rd burst, 10 minutes after the 1st
    assert events[0][1]["section"] == "main" and events[0][1]["servers"] == ["One", "Two"] and events[0][1]["minutes"] == 10
