"""1.69.0 (agent 0.38.0): a reload in place reaches sing-box again; podkop's IP
lists are kept in RAM and put back when podkop's update fails or hangs."""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "router/podkop-agent"
REL = ROOT / "router/reliability.sh"


def _block(path, start, end):
    return subprocess.run(["sed", "-n", f"/{start}/,/{end}/p", str(path)], capture_output=True, text=True, check=True).stdout


# --- the reload in place (1.68.0 sent jq's program text to kill as the pid) ---------------

def test_a_reload_signals_sing_box_with_its_pid(tmp_path):
    code = _block(AGENT, "^hot_apply() {", "^}") + _block(AGENT, "^HEALTH_JQ=", "^}") + _block(AGENT, "^health_add() {", "^}")
    stubs = r'''
D="$1"; RUN="$D/run"; ETC="$D/etc"; VPN_DIR="$D/vpn"; mkdir -p "$RUN" "$ETC"
singbox_pid() { echo 42; }
podkop_start_state() { echo 0; }
uci() { echo "$D/config.json"; }
podkop_build() { cp "$D/build.json" "$1"; }
protect_ok() { :; }
kill() { echo "kill $*" >> "$D/calls"; }
sleep() { :; }
proxies() { echo '{"proxies": {"main-1-out": {}, "main-out": {}}}'; }
reapply_pins() { :; }
dns_ok() { :; }
logger() { :; }
static_json() { echo '{"engine_rev": 31}'; }
PATH="$D/bin:$PATH"
'''
    (tmp_path / "build.json").write_text(json.dumps({"outbounds": [{"tag": "main-1-out"}, {"tag": "main-out"}]}))
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sing-box").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "bin/sing-box").chmod(0o755)
    p = subprocess.run(["sh", "-c", stubs + code + "\nhot_apply 'apply 1' force", "sh", str(tmp_path)],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["kill -HUP 42"]


# --- podkop's IP lists ------------------------------------------------------------------------

START = "Thu Dec 17 {t} 2026 user.notice podkop: [info] \U0001f504 Starting lists update..."
OK = "Thu Dec 17 {t} 2026 user.notice podkop: [info] ✅ Lists update completed successfully"
GH = "Thu Dec 17 {t} 2026 user.notice podkop: [info] ❌ GitHub connection check failed after 10 attempts"
DL = "Thu Dec 17 {t} 2026 user.notice podkop: [error] Download meta list failed"
CFG = {"sections": [{"name": "settings", "type": "settings", "options": {}},
                    {"name": "meta", "type": "section", "options": {"connection_type": "proxy", "community_lists": ["meta", "discord"]}}]}
SUBNETS = ["1.2.3.4", {"prefix": {"addr": "5.6.0.0", "len": 16}}, {"range": ["9.9.9.1", "9.9.9.9"]}]

NFT = r'''#!/bin/sh
# a fake nft: sets are files in $D/sets (nft -j format); -f and add are logged
D=$(dirname "$(dirname "$0")")
case "$*" in
  "-j list set inet PodkopTable "*) f="$D/sets/${6}.json"; [ -f "$f" ] && cat "$f" ;;
  "list set inet PodkopTable "*) [ -f "$D/sets/${5}.json" ] ;;
  "list chain inet PodkopTable mangle") [ -f "$D/sets/podkop_subnets.json" ] ;;
  "-f "*) cat "$2" >> "$D/nft.log" ;;
  "add set "*) echo "add set $5" >> "$D/nft.log"; printf '{"nftables": [{"set": {"name": "%s", "elem": []}}]}' "$5" > "$D/sets/$5.json" ;;
  "add rule "*) echo "add rule $*" >> "$D/nft.log" ;;
  *) exit 1 ;;
esac
'''

CURL = r'''#!/bin/sh
# a fake curl: https://<host>/<path> is the file $D/web/<host>/<path>; no network
D=$(dirname "$(dirname "$0")"); out=""
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2 ;; https://*) url=$1; shift ;; *) shift ;; esac; done
f="$D/web/${url#https://}"; echo "$url" >> "$D/fetched"
[ -f "$f" ] && cp "$f" "$out"
'''

STUBS = r'''
D="$1"; RUN="$D/run"; ETC="$D/etc"; PODKOP_LIB="$D/lib"; TAB=$(printf '\t'); mkdir -p "$RUN" "$ETC"
PATH="$D/bin:$PATH"
logread() { cat "$D/log"; }
seen_json() { cat "$D/config.json"; }
logger() { echo "logger $*" >> "$D/calls"; }
event() { echo "event $1 $2" >> "$D/calls"; }
setsid() { echo "setsid $*" >> "$D/calls"; }
date() { if [ "${1:-}" = +%s ]; then cat "$D/now"; else command date "$@"; fi; }
singbox_pid() { echo 42; }
podkop_start_state() { echo 0; }
reply() { printf '%s\n' "$1"; exit 0; }
fail() { echo "FAIL $1 $2"; exit 1; }
'''


class Router:
    def __init__(self, tmp):
        self.d = tmp
        for sub in ("bin", "sets", "lib"):
            (tmp / sub).mkdir(exist_ok=True)
        for name, text in (("nft", NFT), ("curl", CURL)):
            (tmp / f"bin/{name}").write_text(text)
            (tmp / f"bin/{name}").chmod(0o755)
        (tmp / "lib/constants.sh").write_text('NFT_INTERFACE_SET_NAME="interfaces"\nNFT_FAKEIP_MARK="0x00100000"\n')
        (tmp / "config.json").write_text(json.dumps(CFG))
        self.lines, self.now = [], 1_800_000_000

    def set(self, name, elems):
        (self.d / f"sets/{name}.json").write_text(json.dumps({"nftables": [{"metainfo": {}}, {"set": {"name": name, "elem": elems}}]}))

    def flush(self):
        for f in (self.d / "sets").glob("*.json"):
            f.unlink()
        self.set("podkop_subnets", [])

    def log(self, *lines):
        self.lines += lines

    def run(self, script, stdin=""):
        (self.d / "log").write_text("\n".join(self.lines) + "\n")
        (self.d / "now").write_text(str(self.now))
        code = _block(AGENT, "^# --- podkop.s IP lists", "^# --- watchdog")
        p = subprocess.run(["sh", "-c", STUBS + code + "\n" + script, "sh", str(self.d)], input=stdin,
                           capture_output=True, text=True, timeout=60)
        calls = (self.d / "calls").read_text().splitlines() if (self.d / "calls").exists() else []
        (self.d / "calls").unlink(missing_ok=True)
        nft = (self.d / "nft.log").read_text() if (self.d / "nft.log").exists() else ""
        (self.d / "nft.log").unlink(missing_ok=True)
        return p, calls, nft

    def state(self):
        return json.loads((self.d / "run/lists/state.json").read_text())


def test_the_last_update_is_read_from_the_log(tmp_path):
    r = Router(tmp_path)
    cases = [((START, OK), "ok"), ((START, GH), "failed"), ((START, DL, OK), "partial"), ((START,), "running"),
             ((START, GH, START, OK), "ok"), ((START, DL, OK, START, OK), "ok")]
    for lines, want in cases:
        r.lines = [x.format(t=f"00:0{i}:00") for i, x in enumerate(lines)]
        p, _, _ = r.run("lists_last")
        state, run = p.stdout.rstrip("\n").split("\t")
        assert state == want, (lines, p.stdout)
        assert "Starting lists update" in run and run == r.lines[max(i for i, x in enumerate(lines) if x is START)]
    r.lines = ["Thu Dec 17 00:00:00 2026 user.notice podkop-agent: something"]
    assert r.run("lists_last")[0].stdout == ""


def test_a_failed_update_after_a_start_gets_the_copy_back_and_is_tried_again(tmp_path):
    r = Router(tmp_path)
    r.set("podkop_subnets", SUBNETS)
    r.set("podkop_discord_subnets", ["7.7.7.0/24"])
    r.log(START.format(t="00:13:00"), OK.format(t="00:13:20"))
    p, calls, _ = r.run("lists_round")
    assert p.returncode == 0, p.stderr
    copy = json.loads((tmp_path / "run/lists/copy.json").read_text())
    assert copy["sets"] == {"podkop_subnets": ["1.2.3.4", "5.6.0.0/16", "9.9.9.1-9.9.9.9"], "podkop_discord_subnets": ["7.7.7.0/24"]}
    assert copy["from"] == "router" and copy["t"] == r.now
    st = r.state()
    assert st["state"] == "ok" and st["copy"]["count"] == 4 and st["restored"] is None and st["next_try"] is None
    assert calls == []

    # podkop restarted (sets empty; discord's set is made while its list loads) and GitHub did not answer
    r.flush()
    r.log(START.format(t="03:13:40"), GH.format(t="03:15:00"))
    r.now += 3 * 3600
    p, calls, nft = r.run("lists_round")
    assert p.returncode == 0, p.stderr
    assert "add element inet PodkopTable podkop_subnets { 1.2.3.4, 5.6.0.0/16, 9.9.9.1-9.9.9.9 }" in nft
    assert "add set podkop_discord_subnets" in nft and "add rule inet PodkopTable mangle" in nft
    assert "add element inet PodkopTable podkop_discord_subnets { 7.7.7.0/24 }" in nft
    assert any(c.startswith("event lists_restored") and '"count":4' in c for c in calls)
    assert not any(c.startswith("setsid") for c in calls)          # the first try comes LISTS_RETRY later
    st = r.state()
    assert st["state"] == "failed" and st["restored"]["count"] == 4 and st["next_try"] == r.now + 600
    assert st["run"] == "Thu Dec 17 03:13:40 2026"

    # the same failed run: not put back again; 10 min later podkop's update is run again
    r.now += 300
    p, calls, nft = r.run("lists_round")
    assert nft == "" and not any(c.startswith(("event", "setsid")) for c in calls)
    r.now += 300
    p, calls, _ = r.run("lists_round")
    assert [c for c in calls if c.startswith("setsid")] == ["setsid sh -c sleep 0; podkop list_update"]
    assert r.state()["next_try"] == r.now + 1200                   # twice as long after each try

    # it worked: a new copy, no more tries
    r.set("podkop_subnets", SUBNETS)
    r.log(START.format(t="03:26:00"), OK.format(t="03:26:15"))
    r.now += 60
    p, calls, _ = r.run("lists_round")
    st = r.state()
    assert st["state"] == "ok" and st["next_try"] is None and st["copy"]["t"] == r.now
    assert not (tmp_path / "run/lists/retry.n").exists()
    # an update that left the sets empty does not replace the copy
    r.flush()
    r.log(START.format(t="04:13:00"), OK.format(t="04:13:15"))
    r.now += 3600
    r.run("lists_round")
    assert r.state()["copy"]["t"] == r.now - 3600


def test_a_failed_hourly_update_that_emptied_nothing_is_only_tried_again(tmp_path):
    # 12-17 11:13, 16:13, 17:13, 19:13: podkop's GitHub check failed and it left the sets as they were
    r = Router(tmp_path)
    r.set("podkop_subnets", SUBNETS)
    r.log(START.format(t="10:13:00"), OK.format(t="10:13:20"))
    r.run("lists_round")
    r.log(START.format(t="11:13:00"), GH.format(t="11:14:21"))
    r.now += 3600
    p, calls, nft = r.run("lists_round")
    assert p.returncode == 0, p.stderr
    assert nft == "" and not any(c.startswith("event") for c in calls)
    st = r.state()
    assert st["state"] == "failed" and st["restored"] is None and st["next_try"] == r.now + 600


def test_with_no_copy_the_lists_come_from_a_mirror(tmp_path):
    # after a reboot with the manager away; GitHub does not answer, jsDelivr does
    r = Router(tmp_path)
    r.flush()
    cdn = tmp_path / "web/cdn.jsdelivr.net/gh/itdoginfo/allow-domains@main/Subnets/IPv4"
    cdn.mkdir(parents=True)
    (cdn / "meta.lst").write_text("31.13.24.0/21\r\n157.240.0.0/17\n")
    (cdn / "discord.lst").write_text("162.159.128.0/19\n")
    r.log(START.format(t="00:01:00"), GH.format(t="00:02:20"))
    p, calls, nft = r.run("lists_round")
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "fetched").read_text().splitlines() == [
        "https://raw.githubusercontent.com/itdoginfo/allow-domains/main/Subnets/IPv4/discord.lst",
        "https://cdn.jsdelivr.net/gh/itdoginfo/allow-domains@main/Subnets/IPv4/discord.lst",
        "https://cdn.jsdelivr.net/gh/itdoginfo/allow-domains@main/Subnets/IPv4/meta.lst"]
    assert "add element inet PodkopTable podkop_subnets { 31.13.24.0/21, 157.240.0.0/17 }" in nft
    assert "add element inet PodkopTable podkop_discord_subnets { 162.159.128.0/19 }" in nft
    assert any(c.startswith("event lists_restored") and '"from":"cdn.jsdelivr.net"' in c and '"count":3' in c for c in calls)
    # tried once per failed update, not every minute
    (tmp_path / "fetched").unlink()
    r.run("lists_round")
    assert not (tmp_path / "fetched").exists()


def test_with_no_copy_and_no_source_nothing_is_put_in(tmp_path):
    r = Router(tmp_path)
    r.flush()
    r.log(START.format(t="00:01:00"), GH.format(t="00:02:20"))
    p, calls, nft = r.run("lists_round")
    assert p.returncode == 0 and nft == "" and not any(c.startswith("event") for c in calls)
    assert len((tmp_path / "fetched").read_text().splitlines()) == 3      # one try per source
    assert r.state()["state"] == "failed" and r.state()["restored"] is None


def test_a_copy_made_under_other_list_settings_is_not_used(tmp_path):
    r = Router(tmp_path)
    r.set("podkop_subnets", SUBNETS)
    r.log(START.format(t="00:13:00"), OK.format(t="00:13:20"))
    r.run("lists_round")
    cfg = json.loads(json.dumps(CFG))
    cfg["sections"][1]["options"]["community_lists"] = ["telegram"]
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    r.flush()
    r.log(START.format(t="01:13:00"), GH.format(t="01:14:20"))
    p, calls, nft = r.run("lists_round")
    assert p.returncode == 0 and nft == "" and not any(c.startswith("event") for c in calls)


def test_an_update_that_hangs_counts_as_failed(tmp_path):
    r = Router(tmp_path)
    r.set("podkop_subnets", SUBNETS)
    r.log(START.format(t="00:13:00"), OK.format(t="00:13:20"))
    r.run("lists_round")
    r.flush()
    r.log(START.format(t="01:13:00"), "Thu Dec 17 01:13:01 2026 daemon.err podkop[1]: Downloading 'https://x/meta.lst'")
    _, _, nft = r.run("lists_round")
    assert nft == "" and r.state()["state"] == "running"
    r.now += 299
    assert r.run("lists_round")[2] == ""
    r.now += 1
    _, calls, nft = r.run("lists_round")
    assert "1.2.3.4" in nft and r.state()["state"] == "hung"


def test_the_managers_copy_is_taken_and_put_in_when_the_router_has_none(tmp_path):
    r = Router(tmp_path)
    r.flush()
    r.log(START.format(t="00:01:00"), GH.format(t="00:02:20"))
    r.run("lists_round")                       # after a reboot: no copy of its own
    assert r.state()["copy"] is None and r.state()["state"] == "failed"
    key = r.state()["key"]
    sent = {"key": key, "t": r.now - 3600, "sets": {"podkop_subnets": ["1.2.3.0/24", "bad; nft flush ruleset"], "other": ["8.8.8.8"]}}
    p, calls, nft = r.run("cmd_lists_put", json.dumps(sent))
    out = json.loads(p.stdout)
    assert out["stored"] is True and out["state"]["restored"]["from"] == "manager"
    assert nft.strip() == "add element inet PodkopTable podkop_subnets { 1.2.3.0/24 }"
    copy = json.loads((tmp_path / "run/lists/copy.json").read_text())
    assert copy["from"] == "manager" and set(copy["sets"]) == {"podkop_subnets"}
    # an older one, or one for other settings, is not taken
    p, _, _ = r.run("cmd_lists_put", json.dumps({**sent, "t": r.now - 7200}))
    assert json.loads(p.stdout)["stored"] is False
    p, _, _ = r.run("cmd_lists_put", json.dumps({**sent, "key": "0" * 16, "t": r.now}))
    assert json.loads(p.stdout)["stored"] is False
    p, _, _ = r.run("cmd_lists_put", '{"key": 1}')
    assert p.stdout.startswith("FAIL bad_request")
    p, _, _ = r.run("cmd_lists_get")
    assert json.loads(p.stdout)["sets"]["podkop_subnets"] == ["1.2.3.0/24", "bad; nft flush ruleset"]


def test_self_heal_updates_the_lists_after_a_failed_github_check(tmp_path):
    # 0.37 looked only for "[error] Download ... failed": podkop's GitHub check never logs that
    r = Router(tmp_path)
    heal = _block(REL, "^heal_lists() {", "^}")
    r.log(START.format(t="11:13:00"), GH.format(t="11:14:21"))
    p, calls, _ = r.run(heal + "\nmkdir -p $RUN/heal; heal_lists")
    assert p.returncode == 0, p.stderr
    assert "setsid sh -c sleep 30; podkop list_update" in calls
    r.log(START.format(t="12:13:00"), OK.format(t="12:13:20"))
    (tmp_path / "run/heal/lists.t").unlink()
    _, calls, _ = r.run(heal + "\nheal_lists")
    assert not any(c.startswith("setsid") for c in calls)


# --- the manager: its copy of the lists, restarting podkop for rules whose sites do not open ---

import asyncio  # noqa: E402

import pytest  # noqa: E402

from podkop_manager import sites  # noqa: E402
from podkop_manager.agent import AgentError  # noqa: E402
from podkop_manager.db import DB  # noqa: E402
from podkop_manager.hub import Hub, RouterRuntime  # noqa: E402

COPY = {"key": "k1", "run": "x", "t": 1000, "from": "router", "sets": {"podkop_subnets": ["1.2.3.0/24", "4.4.4.4"]}}


class Agent:
    def __init__(self):
        self.calls = []

    async def call(self, *args, payload=None, timeout=60):
        self.calls.append((args, payload))
        if args[0] == "lists-get":
            return COPY
        return {}


def _hub(tmp_path):
    db = DB(tmp_path / "m.db")
    rid = db.add_router("home", "router", 22, "ssh-ed25519 AAAA")
    hub = Hub(db, tmp_path / "key", ROOT)
    rt = RouterRuntime(db.router(rid), tmp_path / "key")
    rt.agent = Agent()
    hub.routers[rid] = rt
    hub.events = []
    hub._event = lambda rt, typ, data: hub.events.append((typ, data))
    return db, hub, rt, rid


def _status(lists, caps=("lists",)):
    return {"agent": {"capabilities": list(caps)}, "podkop": {"running": True, "busy": False}, "lists": lists}


def test_the_manager_keeps_the_routers_newest_copy_and_sends_it_back_after_a_reboot(tmp_path):
    db, hub, rt, rid = _hub(tmp_path)

    async def go():
        rt.status = _status({"state": "ok", "key": "k1", "copy": {"t": 1000, "key": "k1", "from": "router", "count": 2}})
        await hub.sync_lists(rt)
        assert [c[0] for c in rt.agent.calls] == [("lists-get",)]
        assert db.get_setting(f"lists_copy:{rid}")["sets"] == COPY["sets"]
        assert rt.lists_copy == {"t": 1000, "key": "k1", "count": 2} and rt.lists_busy is False
        rt.agent.calls.clear()
        await hub.sync_lists(rt)                           # the same copy: nothing to read
        assert rt.agent.calls == []
        # a reboot: no copy on the router, and GitHub does not answer
        rt.status = _status({"state": "failed", "key": "k1", "copy": None})
        await hub.sync_lists(rt)
        assert rt.agent.calls == [(("lists-put",), COPY)]
        await hub.sync_lists(rt)                           # not again at once
        assert len(rt.agent.calls) == 1
        # other list settings on the router now: this copy is not for them
        rt.agent.calls.clear(); rt.lists_sent = 0
        rt.status = _status({"state": "failed", "key": "k2", "copy": None})
        await hub.sync_lists(rt)
        assert rt.agent.calls == []
        # an older agent: nothing asked
        rt.status = _status({"state": "failed", "key": "k1", "copy": None}, caps=())
        await hub.sync_lists(rt)
        assert rt.agent.calls == []
    asyncio.run(go())


def _verdicts(**states):
    return {r: {"state": s, "sites": {f"{r}.example": {"ok": s == "ok", "server": s == "bad"}}} for r, s in states.items()}


def test_podkop_is_restarted_when_a_rules_sites_stay_shut_while_others_open(tmp_path):
    db, hub, rt, rid = _hub(tmp_path)
    rt.status = _status(None)
    opts = dict(sites.DEFAULTS)
    started = []
    hub._background = lambda rt, coro: (started.append(coro), coro.close())
    t0 = 1_800_000_000
    rt.sites = {"rules": _verdicts(meta="ok", main="ok", youtube="ok")}
    hub.restart_check(rt, opts, t0 - 60)           # seen working since the manager started
    rt.sites = {"rules": _verdicts(meta="bad", main="ok")}
    hub.restart_check(rt, opts, t0)
    hub.restart_check(rt, opts, t0 + 599)
    assert started == []
    hub.restart_check(rt, opts, t0 + 600)
    assert len(started) == 1 and rt.restart_spent == {"meta"}
    # still shut: not again for that rule (the restart did not bring it back), nor within the hour for another
    rt.sites = {"rules": _verdicts(meta="bad", main="ok", youtube="bad")}
    hub.restart_check(rt, opts, t0 + 1300)
    hub.restart_check(rt, opts, t0 + 2000)
    assert len(started) == 1
    hub.restart_check(rt, opts, t0 + 600 + 3600)
    assert len(started) == 2 and rt.restart_spent == {"meta", "youtube"}
    assert db.get_setting(f"auto_restart_at:{rid}") == t0 + 600 + 3600
    # meta opens again: it may ask again later
    rt.sites = {"rules": _verdicts(meta="ok", main="ok", youtube="bad")}
    hub.restart_check(rt, opts, t0 + 5000)
    assert rt.restart_spent == {"youtube"} and "meta" not in rt.site_bad_since


@pytest.mark.parametrize("case", ["all_bad", "off", "pinned", "busy", "site_fault", "vpn", "heal_down", "never_ok", "redeploy"])
def test_podkop_is_not_restarted(tmp_path, case):
    db, hub, rt, rid = _hub(tmp_path)
    rt.status = _status(None)
    opts = dict(sites.DEFAULTS)
    if case != "never_ok":                  # a rule broken since the manager started: a restart is no cure
        rt.site_ok_seen = {"meta", "main"}
    rules = _verdicts(meta="bad", main="ok")
    if case == "all_bad":                   # every rule fails: the line, not podkop
        rules = _verdicts(meta="bad", main="bad")
    elif case == "off":
        opts["auto_restart"] = False
    elif case == "pinned":
        rt.status["pins"] = [{"section": "meta", "server": "meta-1-out"}]
    elif case == "busy":
        rt.status["podkop"]["busy"] = True
    elif case == "site_fault":              # the site's fault, not its server's
        rules["meta"]["sites"]["meta.example"]["server"] = False
    elif case == "vpn":                     # its tunnel is down: podkop's restart does not bring it up
        rt.config = {"config": {"sections": [{"name": "meta", "type": "section", "options": {"connection_type": "vpn"}}]}}
    elif case == "heal_down":               # no server of it answers (or its kill switch refuses)
        rt.status["heal"] = {"groups": {"meta": {"dead_since": 1}}}
    elif case == "redeploy":                # restarted 20 min ago by a manager that has since been redeployed
        db.set_setting(f"auto_restart_at:{rid}", 1_800_003_600 - 1200)
    rt.sites = {"rules": rules}
    started = []
    hub._background = lambda rt, coro: (started.append(coro), coro.close())
    hub.restart_check(rt, opts, 1_800_000_000)
    hub.restart_check(rt, opts, 1_800_003_600)
    assert started == []


def test_the_restart_is_logged_and_a_failure_too(tmp_path):
    db, hub, rt, rid = _hub(tmp_path)

    async def go():
        await hub.restart_for_sites(rt, ["meta"], 10)
        assert rt.agent.calls == [(("service", "restart"), None)]

        async def refuse(*a, **k):
            raise AgentError("timeout", "no answer in 90 s")
        rt.agent.call = refuse
        await hub.restart_for_sites(rt, ["meta"], 10)
    asyncio.run(go())
    # (1.71: "podkop restarted" is said only once the router took it; "busy" is tried again, see test_v171_failover.py)
    assert [e[0] for e in hub.events] == ["podkop_restart_sites", "podkop_restart_failed"]


def test_restart_settings_are_checked():
    assert sites.settings({"auto_restart": False, "restart_after": 900})["restart_after"] == 900
    with pytest.raises(ValueError, match="restart_after"):
        sites.settings({"restart_after": 60})
    with pytest.raises(ValueError, match="auto_restart"):
        sites.settings({"auto_restart": "yes"})
