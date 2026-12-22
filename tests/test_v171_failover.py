"""1.71.0, moving a rule off a failing server: the rule that owns the server is
the one moved, segments' failures count for it, an outage of the line is not
blamed on single servers, and a try that moves nothing leaves an event."""
import asyncio
import json
import time

import pytest
from test_heal import FakeAgent, _cfg
from test_heal import _hub as _heal_hub

from podkop_manager import podkop, reliability, sites
from podkop_manager.agent import AgentError

SHUT = {"ip": "198.18.0.1", "exit": 28, "code": 0, "seconds": 10}
OPEN = {"ip": "198.18.0.2", "exit": 0, "code": 200, "seconds": 0.3}
LINE = ("[1 5.0s] connection: open connection to {dest} using outbound/urltest[{rule}-urltest-out]: "
        "outbound/vless[{tag}]: context deadline exceeded | request destination={dest} outbound={rule}-urltest-out")


def _urltest(name, servers=3, **options):
    return {"name": name, "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "urltest", **options,
        "urltest_proxy_links": [f"vless://u@{name}{i}.example:443#{name}{i}" for i in range(1, servers + 1)]}}


def _segment(name, lst, to="main"):
    return {"name": name, "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "outbound", "community_lists": [lst],
        "outbound_json": json.dumps({"type": "selector", "outbounds": [f"{to}-out"]})}}


class Agent:
    """Answers site checks from `shut` (every other site opens) and moves whatever it is asked to."""
    def __init__(self):
        self.calls, self.shut = [], set()

    async def call(self, name, *args, payload=None, timeout=60):
        self.calls.append((name, args, payload))
        if name == "site-check":
            return {d: SHUT if d in self.shut else OPEN for d in payload["domains"]}
        return {"section": args[0], "switched": True}

    @property
    def moves(self):
        return [(args[0], payload["url"]) for name, args, payload in self.calls if name == "server-switch"]


def _hub(tmp_path, *sections, caps=("site-check", "server-switch", "server-hold")):
    cfg = {"sections": list(sections)}
    db, hub, rt, rid = _heal_hub(tmp_path, cfg)
    rt.agent, rt.online, rt.checked = Agent(), True, 9e18
    rt.config = {"config": cfg, "fingerprint": "fp"}
    rt.status = {"fingerprint": "fp", "agent": {"capabilities": list(caps)}, "safe_mode": {"on": False}}
    groups = []
    for s in sections:
        n, o = s["name"], s["options"]
        if o.get("proxy_config_type") == "urltest":
            groups += [{"name": f"{n}-out", "now": f"{n}-urltest-out"}, {"name": f"{n}-urltest-out", "now": f"{n}-1-out"}]
        elif o.get("proxy_config_type") == "outbound":
            groups.append({"name": f"{n}-out", "now": json.loads(o["outbound_json"])["outbounds"][0]})
    rt.proxies = {"groups": groups}
    return db, hub, rt


def _fail(hub, rt, tag, dests=("a.example:443", "b.example:443", "c.example:443")):
    """These connections through this server fail (sing-box's log)."""
    async def go():
        for d in dests:
            hub._server_error(rt, reliability.log_observation(LINE.format(tag=tag, rule=tag.split("-")[0], dest=d)))
        await asyncio.sleep(0)              # the switch runs in the background
    asyncio.run(go())


def _check(hub, rt, rounds=2, **opts):
    async def go():
        for _ in range(rounds):
            await hub.check_sites(rt, dict(sites.DEFAULTS, **opts))
            await asyncio.sleep(0)
    asyncio.run(go())


def _events(db, rt, etype):
    return [e["data"] for e in db.events(rt.id) if e["type"] == etype]


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


# --- the rule that owns the failing server ------------------------------------------------------

def test_a_failing_server_moves_its_own_rule_not_a_segment_listed_first(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _segment("discord", "discord"), _urltest("yt"), _urltest("main"))
    assert set(reliability.selections(rt.config["config"], rt.proxies).values()) == {"main-1-out", "yt-1-out"}
    _fail(hub, rt, "main-1-out")
    assert [m[0] for m in rt.agent.moves] == ["main"]
    _fail(hub, rt, "yt-1-out")                  # a rule whose own servers fail
    assert [m[0] for m in rt.agent.moves] == ["main", "yt"]
    _fail(hub, rt, "yt-2-out")                  # not in use now: nothing to move, nothing to say
    assert len(rt.agent.moves) == 2 and _events(db, rt, "server_not_moved") == []


def test_a_held_rule_behind_a_segment_moves_with_automatic_moves_off(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _urltest("main"))
    db.set_setting(f"site_checks:{rt.id}", dict(sites.DEFAULTS, auto_switch=False))
    _fail(hub, rt, "main-1-out")
    assert rt.agent.moves == []
    db.set_setting(f"hold:{rt.id}", ["main"])
    _fail(hub, rt, "main-1-out")
    assert [m[0] for m in rt.agent.moves] == ["main"]


# --- segments' sites count for the rule whose server they use -------------------------------------

def test_shut_segments_move_the_rule_whose_server_they_use(tmp_path):
    """main has only a list of many services: no site of its own to check."""
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _segment("discord", "discord"),
                       _urltest("yt", community_lists=["youtube"]), _urltest("main", community_lists=["russia_inside"]))
    rt.agent.shut = {"www.instagram.com", "discord.com"}
    _check(hub, rt, 1)
    assert rt.sites["rules"]["main"]["state"] == "none" and rt.sites["rules"]["meta"]["state"] == "bad"
    assert rt.site_fails["main"] == 1 and rt.agent.moves == []       # two segments, one round: counted once
    _check(hub, rt, 1)
    assert rt.agent.moves == [("main", "https://www.instagram.com/")]
    assert rt.site_fails["main"] == 0                    # moved: counted from the start again


def test_a_rule_is_tested_with_its_own_site_when_that_is_shut_too(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _urltest("yt", community_lists=["youtube"]),
                       _urltest("main", user_domains=["shop.example.com"]))
    rt.agent.shut = {"www.instagram.com", "shop.example.com"}
    _check(hub, rt)
    assert rt.agent.moves == [("main", "https://shop.example.com/")]


def test_one_segments_dead_site_does_not_move_main_while_another_on_its_server_opens(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _segment("discord", "discord"),
                       _urltest("main", community_lists=["russia_inside"]))
    rt.agent.shut = {"www.instagram.com"}
    _check(hub, rt, 4)
    assert rt.agent.moves == [] and not rt.site_fails.get("main")


def test_a_segments_dead_site_does_not_stop_mains_own_moves(tmp_path, clock):
    """No server of main opens the segment's site: that site waits NONE_PAUSE, main only SWITCH_PAUSE."""
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _urltest("main"), _urltest("yt", community_lists=["youtube"]))
    real = rt.agent.call

    async def call(name, *args, payload=None, timeout=60):
        r = await real(name, *args, payload=payload, timeout=timeout)
        return {"section": args[0], "switched": False, "reason": "none of its servers opens the site"} if name == "server-switch" else r
    rt.agent.call = call
    rt.agent.shut = set(sites.picks(rt.config["config"], {}, {})["meta"]["domains"])
    _check(hub, rt)
    assert [m[0] for m in rt.agent.moves] == ["main"]
    clock[0] += sites.SWITCH_PAUSE + 1
    _check(hub, rt)
    assert len(rt.agent.moves) == 1                     # the dead site is not tested again yet
    _fail(hub, rt, "main-1-out")                        # but a server that fails real connections is left
    assert len(rt.agent.moves) == 2
    clock[0] += sites.NONE_PAUSE + 1
    _check(hub, rt)
    assert len(rt.agent.moves) == 3


def test_no_move_when_the_segments_and_the_other_rules_all_fail(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _urltest("yt", community_lists=["youtube"]), _urltest("main"))
    rt.agent.shut = {"www.instagram.com", "www.youtube.com"}
    _check(hub, rt, 3)
    assert rt.agent.moves == []


@pytest.mark.parametrize("to", ["main-urltest", "main-2"])
def test_a_segment_on_another_server_than_main_now_does_not_move_main(tmp_path, to):
    """main was moved (it is on main-3, and works); the segment follows podkop's URLTest or one fixed server."""
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta", to), _urltest("yt", community_lists=["youtube"]),
                       _urltest("main", user_domains=["shop.example.com"]))
    next(g for g in rt.proxies["groups"] if g["name"] == "main-out")["now"] = "main-3-out"
    rt.agent.shut = {"www.instagram.com"}
    _check(hub, rt, 3)
    assert rt.sites["rules"]["main"]["state"] == "ok" and rt.agent.moves == []
    assert [e["section"] for e in _events(db, rt, "server_not_moved")] == ["meta"]


# --- the test site of a move asked for by the log ---------------------------------------------------

def test_only_a_web_port_gives_the_test_site(tmp_path):
    db, hub, rt = _hub(tmp_path, _urltest("main"))
    _fail(hub, rt, "main-1-out", ("web.example.com:443", "imap.example.com:993", "push.example.com:5223"))
    assert rt.agent.moves == [("main", "https://web.example.com/")]
    rt.switch_after.clear()
    _fail(hub, rt, "main-1-out", ("imap.example.com:993", "imap.example.com:993", "push.example.com:5223"))
    assert rt.agent.moves[1:] == [("main", f"https://{sites.HOLD_SITE}/")]


# --- an outage of the line is not the servers' fault ------------------------------------------------

@pytest.mark.parametrize("order", ["one_after_another", "interleaved"])
def test_an_outage_twice_a_day_marks_no_server(tmp_path, clock, order):
    db, hub, rt = _hub(tmp_path, *[_urltest(r) for r in ("a", "b", "c", "d")])
    tags = [f"{r}-1-out" for r in ("a", "b", "c", "d")]
    for _ in range(2):
        for tag in ([t for t in tags for _ in range(10)] if order == "one_after_another" else tags * 10):
            clock[0] += 1
            _fail(hub, rt, tag, (f"s{int(clock[0]) % 7}.example:443",))
        clock[0] += 6 * 3600
    assert hub.bad_servers(rt.id) == {}
    assert not any(b["bursts"] for b in db.get_setting(f"bad_servers:{rt.id}", {}).values())


def test_an_outage_takes_back_the_mark_it_made_and_keeps_the_servers_own_burst(tmp_path, clock):
    db, hub, rt = _hub(tmp_path, *[_urltest(r) for r in ("a", "b", "c")])
    key = podkop.server_key("vless://u@a1.example:443")
    _fail(hub, rt, "a-1-out")                       # its own fault
    own = clock[0]
    clock[0] += 3600
    _fail(hub, rt, "a-1-out")                       # the line goes: a, b, then c
    assert list(hub.bad_servers(rt.id)) == [key]
    clock[0] += 10
    _fail(hub, rt, "b-1-out")
    assert list(hub.bad_servers(rt.id)) == [key]    # two servers: not the line yet
    clock[0] += 10
    _fail(hub, rt, "c-1-out")
    assert hub.bad_servers(rt.id) == {}
    assert db.get_setting(f"bad_servers:{rt.id}")[key]["bursts"] == [own]
    clock[0] += 3600
    _fail(hub, rt, "a-1-out")                       # its own fault again: twice in a day
    assert list(hub.bad_servers(rt.id)) == [key]


def test_an_outage_leaves_an_older_mark_alone(tmp_path, clock):
    db, hub, rt = _hub(tmp_path, *[_urltest(r) for r in ("a", "b", "c")])
    _fail(hub, rt, "a-1-out")
    clock[0] += 3600
    _fail(hub, rt, "a-1-out")
    before = hub.bad_servers(rt.id)
    assert len(before) == 1
    clock[0] += 3600
    for r in ("a", "b", "c"):
        _fail(hub, rt, f"{r}-1-out")
    after = hub.bad_servers(rt.id)
    assert list(after) == list(before) and [b["until"] for b in after.values()] == [b["until"] for b in before.values()]


def test_one_bad_server_listed_in_three_rules_is_not_the_line(tmp_path, clock):
    rules = [_urltest(r) for r in ("a", "b", "c")]
    for s in rules:
        s["options"]["urltest_proxy_links"][0] = f"vless://u@shared.example:443#{s['name']}"
    db, hub, rt = _hub(tmp_path, *rules)
    for bad in ([], ["vless://u@shared.example:443"]):          # one burst of it, then the second in a day
        for r in ("a", "b", "c"):
            clock[0] += 10
            _fail(hub, rt, f"{r}-1-out")
        assert list(hub.bad_servers(rt.id)) == bad
        clock[0] += 3600


# --- podkop's restart for shut rules: a busy router is asked again -----------------------------------

def _restart_hub(tmp_path):
    db, hub, rt = _hub(tmp_path, _urltest("main"), _urltest("yt"))
    rt.status["podkop"] = {"running": True, "busy": False}
    rt.site_ok_seen = {"main", "yt"}
    rt.sites = {"rules": {"main": {"state": "bad", "sites": {"a.example": {"ok": False, "server": True}}},
                          "yt": {"state": "ok", "sites": {"b.example": {"ok": True}}}}}
    return db, hub, rt


def _restart_day(hub, rt, clock, hours):
    async def go():
        end = clock[0] + hours * 3600
        while clock[0] < end:
            hub.restart_check(rt, sites.DEFAULTS)
            for _ in range(3):
                await asyncio.sleep(0)
            clock[0] += 60
    asyncio.run(go())


def test_a_restart_refused_as_busy_is_asked_again_in_five_minutes(tmp_path, clock):
    db, hub, rt = _restart_hub(tmp_path)
    asked, busy = [], [True]

    async def call(name, *args, payload=None, timeout=60):
        asked.append(clock[0])
        if busy[0]:
            raise AgentError("busy", "an apply is running")
        return {}
    rt.agent.call = call
    _restart_day(hub, rt, clock, 0.4)
    assert len(asked) == 3 and {b - a for a, b in zip(asked, asked[1:])} == {300}
    assert db.events(rt.id) == []                   # nothing happened: no notification for each try
    busy[0] = False
    _restart_day(hub, rt, clock, 24)
    assert len(asked) == 4 and rt.restart_spent == {"main"}          # it ran: spent, as before
    assert [e["type"] for e in db.events(rt.id)] == ["podkop_restart_sites"]


@pytest.mark.parametrize("code", ["timeout", "unreachable"])
def test_a_restart_that_may_have_run_is_not_asked_again(tmp_path, clock, code):
    db, hub, rt = _restart_hub(tmp_path)
    asked = []

    async def call(name, *args, payload=None, timeout=60):
        asked.append(name)
        raise AgentError(code, "no answer")
    rt.agent.call = call
    _restart_day(hub, rt, clock, 24)
    assert len(asked) == 1 and rt.restart_spent == {"main"}
    assert [e["type"] for e in db.events(rt.id)] == ["podkop_restart_failed"]


# --- self-heal: a rule that goes down while a probe runs --------------------------------------------

def test_the_follow_up_heal_probe_starts_from_the_ending_one(tmp_path):
    """With the real start_probe: _finish_probe runs inside the probe's own task."""
    cfg = _cfg(["vless://u@one.example:443#a"])
    db, hub, rt, rid = _heal_hub(tmp_path, cfg)
    db.set_probe_settings(rid, keys=["https://sub.example/k"])
    rt.agent = FakeAgent(cfg)
    rt.heal_sections = {"main", "yt"}
    run = db.add_probe_run(rid, "heal", sections=["main"])

    async def go():
        hub.probes[rid] = first = asyncio.create_task(hub._finish_probe(rt, run, "heal", {"state": "failed", "log": []}, {"main"}))
        await first
        assert hub.probes[rid] is not first and not hub.probes[rid].done()      # the new one is followed
        with pytest.raises(AgentError, match="already running"):
            await hub.start_probe(rid)
        hub.probes[rid].cancel()
    asyncio.run(go())
    assert [c[0] for c in rt.agent.calls].count("probe-start") == 1
    assert db.one("SELECT sections FROM probe_runs WHERE id != ?", run)["sections"] == '["yt"]'
    assert "a probe is already running" not in str(db.events(rid))


# --- a try that finds no rule to move leaves an event --------------------------------------------------

def test_a_rule_that_cannot_be_moved_is_reported_once_an_hour(tmp_path, clock):
    fixed = _urltest("main")
    fixed["options"]["proxy_config_type"] = "selector"
    fixed["options"]["selector_proxy_links"] = fixed["options"].pop("urltest_proxy_links")
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), fixed, _urltest("yt", community_lists=["youtube"]))
    rt.proxies["groups"].append({"name": "main-out", "now": "main-1-out"})
    _fail(hub, rt, "main-1-out")
    assert rt.agent.moves == []
    (e,) = _events(db, rt, "server_not_moved")
    assert e == {"section": "main", "why": "main-1-out failed 3 times in 5 min", "reason": "it does not choose its server by URLTest"}
    _fail(hub, rt, "main-1-out")
    rt.agent.shut = {"www.instagram.com"}
    _check(hub, rt, 3)                              # the site checks find the same: no second line
    assert len(_events(db, rt, "server_not_moved")) == 1
    clock[0] += sites.DEGRADED_QUIET
    _check(hub, rt, 1)
    assert [x["why"] for x in _events(db, rt, "server_not_moved")][0] == "its sites did not open"
    assert len(_events(db, rt, "server_not_moved")) == 2


def test_segments_of_a_rule_with_one_server_are_reported_as_that_rule(tmp_path):
    one = {"name": "main", "type": "section", "options": {
        "connection_type": "proxy", "proxy_config_type": "url", "proxy_string": "vless://u@one.example:443#one"}}
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _segment("discord", "discord"), one,
                       _urltest("yt", community_lists=["youtube"]))
    rt.agent.shut = {"www.instagram.com", "discord.com"}
    _check(hub, rt, 3)
    assert [e["section"] for e in _events(db, rt, "server_not_moved")] == ["main"]


def test_nothing_is_reported_while_the_rules_servers_are_not_known(tmp_path):
    db, hub, rt = _hub(tmp_path, _segment("meta", "meta"), _urltest("main", user_domains=["shop.example.com"]))
    rt.proxies = None                               # sing-box's API did not answer
    rt.agent.shut = {"www.instagram.com"}
    _check(hub, rt, 3)
    assert rt.agent.moves == [] and _events(db, rt, "server_not_moved") == []


def test_an_agent_that_cannot_move_a_rule_is_reported(tmp_path):
    db, hub, rt = _hub(tmp_path, _urltest("main"), caps=("site-check",))
    _fail(hub, rt, "main-1-out")
    assert [e["reason"] for e in _events(db, rt, "server_not_moved")] == ["the router's podkop-agent is too old: update it"]


def test_a_vpn_rule_has_no_servers_to_report(tmp_path):
    db, hub, rt = _hub(tmp_path, {"name": "work", "type": "section", "options": {
        "connection_type": "vpn", "interface": "tun0", "user_domains": ["intra.example.com"]}},
        _urltest("yt", community_lists=["youtube"]))
    rt.agent.shut = {"intra.example.com"}
    _check(hub, rt, 3)
    assert rt.sites["rules"]["work"]["state"] == "bad" and db.events(rt.id) == []


# --- safe mode: plain podkop, nothing is moved or held ------------------------------------------------

def test_nothing_is_moved_or_held_in_safe_mode(tmp_path):
    db, hub, rt = _hub(tmp_path, _urltest("main"))
    db.set_setting(f"hold:{rt.id}", ["main"])
    rt.status["safe_mode"] = {"on": True, "since": 1, "reason": "test", "trial": False}
    _fail(hub, rt, "main-1-out")
    asyncio.run(hub.keep_holds(rt))
    assert rt.agent.calls == [] and _events(db, rt, "server_not_moved") == []
    rt.status["safe_mode"] = {"on": False}              # left: at once, no pause was started
    asyncio.run(hub.keep_holds(rt))
    _fail(hub, rt, "main-1-out")
    assert [c[:2] for c in rt.agent.calls] == [("server-switch", ("main", "hold")), ("server-switch", ("main",))]
