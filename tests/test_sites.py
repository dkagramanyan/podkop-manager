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
    assert text.count('"server-watch","site-check"]') == 3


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
    assert p["netflix"]["domains"] == ["netflix.com"]         # its first domain only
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
    assert rules["chatgpt"]["state"] == "warn" and "openai.com: no answer" in rules["chatgpt"]["text"]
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
