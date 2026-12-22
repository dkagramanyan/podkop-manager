"""1.71.0, the router's side (podkop-agent): server moves in the log, applies that
need no reload or meet a provider's line that is down, upgrades of podkop-engine
seen at once, safe mode, the kill switch's resolved addresses, the lists copy's key."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from test_heal import GUARD_STUBS, PODKOP
from test_heal import Router as GuardRouter
from test_sites import _switch
from test_v169 import CFG as LISTS_CFG
from test_v169 import OK, START, SUBNETS
from test_v169 import Router as ListsRouter

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "router/podkop-agent"
SITE = json.dumps({"url": "https://example.com/"})


def _agent_file(d, reliability=False, dispatch=False):
    """The agent with its folders in d; without its command line, to be read by a test."""
    text = AGENT.read_text()
    for old, new in (("ETC=/etc/podkop-agent\n", f"ETC={d}/etc\n"), ("RUN=/tmp/podkop-agent\n", f"RUN={d}/run\n"),
                     ("CFG=/etc/config/podkop\n", f"CFG={d}/podkop.uci\n"), ("/usr/bin/podkop ", f"{d}/bin/podkop "),
                     ("/usr/share/podkop-agent/reliability.sh", str(ROOT / "router/reliability.sh") if reliability else f"{d}/none")):
        assert old in text, old
        text = text.replace(old, new)
    if not dispatch:
        text = text[:text.index("\n# --- dispatch ---")] + "\n"
    (d / "agent.sh").write_text(text)
    for sub in ("etc", "run/jobs", "bin"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d / "agent.sh"


def _calls(d):
    f = d / "calls"
    out = f.read_text().splitlines() if f.exists() else []
    f.unlink(missing_ok=True)
    return out


# --- server moves on the Logs page ---------------------------------------------------------

LOGGER = 'logger() { shift 2; echo "$*" >> "$D/log"; }\n'


def _switch_log(tmp_path, body, stdin=SITE):
    r = _switch(tmp_path, LOGGER + body, stdin)
    f = tmp_path / "log"
    lines = f.read_text().splitlines() if f.exists() else []
    f.unlink(missing_ok=True)
    return r, lines


def test_every_outcome_of_a_server_switch_is_one_log_line(tmp_path):
    r, lines = _switch_log(tmp_path, "cmd_server_switch main")
    assert json.loads(r.stdout)["switched"] is False
    assert lines == ["server switch main: stays on main-3-out, none of its servers opens example.com "
                     "(main-1-out no, main-2-out no, main-3-out no)"]
    (tmp_path / "delay.main-2-out").write_text("250")
    _, lines = _switch_log(tmp_path, "cmd_server_switch main")
    assert lines == ["server switch main: main-3-out -> main-2-out, example.com (main-1-out no, main-2-out 250 ms, main-3-out no)"]
    _, lines = _switch_log(tmp_path, "cmd_server_switch main")
    assert lines == ["server switch main: stays on main-2-out, it opens example.com now "
                     "(main-1-out no, main-2-out 250 ms, main-3-out no)"]


def test_a_refused_server_switch_is_logged_with_its_reason(tmp_path):
    r, lines = _switch_log(tmp_path, "heal_wan() { return 1; }; cmd_server_switch main")
    assert r.stderr.startswith("wan_down") and lines == ["server switch main refused: the provider's line does not answer"]
    (tmp_path / "etc/pins").write_text("main\tabc\n")
    r, lines = _switch_log(tmp_path, "cmd_server_switch main")
    assert r.stderr.startswith("pinned") and lines == ["server switch main refused: section main has a pinned server"]
    (tmp_path / "applying").write_text("")
    r, lines = _switch_log(tmp_path, "cmd_server_switch main")
    assert r.stderr.startswith("busy") and lines == ["server switch main refused: configuration is being applied"]


def test_a_hold_that_is_tried_every_minute_does_not_fill_the_log(tmp_path):
    avoid = json.dumps({"url": "https://example.com/", "avoid": ["main-3-out"]})
    r, lines = _switch_log(tmp_path, "heal_wan() { return 1; }; cmd_server_switch main hold")
    assert r.stderr.startswith("wan_down") and lines == []
    r, lines = _switch_log(tmp_path, "cmd_server_switch main hold", avoid)
    assert "none of its servers" in r.stdout and lines == []
    (tmp_path / "delay.main-1-out").write_text("90")                  # a move is logged
    r, lines = _switch_log(tmp_path, "cmd_server_switch main hold", avoid)
    assert json.loads(r.stdout)["to"] == "main-1-out" and len(lines) == 1 and "main-3-out -> main-1-out" in lines[0]


def test_the_daemons_move_of_a_held_rule_is_logged(tmp_path):
    (tmp_path / "delay.main-3-out").write_text("80")
    _switch_log(tmp_path, "cmd_server_switch main hold")
    p = json.loads((tmp_path / "proxies.json").read_text())
    p["proxies"]["main-urltest-out"]["now"] = "main-1-out"
    p["proxies"]["main-1-out"] = {"history": [{"delay": 60}]}
    (tmp_path / "proxies.json").write_text(json.dumps(p))
    (tmp_path / "delay.main-3-out").unlink()
    assert _switch_log(tmp_path, "swap_round")[1] == []
    assert _switch_log(tmp_path, "swap_round")[1] == ["server switch main: main-3-out -> main-1-out, its server failed the test twice (held rule)"]


# --- applies ----------------------------------------------------------------------------------

# podkop and sing-box: a config is built from the links without their names, sing-box
# takes it at HUP or at a restart. $D/nodns: DNS does not answer; $D/linedown: nor does
# the provider's line. A link with "bad": its rule has no outbound; "dead": sing-box dies.
APPLY_STUBS = r'''
D=$1
config_json() { cat "$D/now.json"; }
install_config() {
  echo x > "$CFG"
  if [ "$1" = "$RUN/stage/podkop" ]; then cp "$RUN/jobs/$_id.conf" "$D/now.json"; else cp "$D/old.json" "$D/now.json"; fi; }
backup_config() { echo "$D/backup"; }
validate() { tick 12; echo '[]'; }
podkop_enabled() { :; }
podkop_start_state() { echo 0; }
uci() { case "$*" in *config_path*) echo "$D/sb.json" ;; esac; }
PATH="$D/bin:$PATH"
tick() { echo $(( $(cat "$D/clock") + $1 )) > "$D/clock"; }
date() { if [ "${1:-}" = +%s ]; then cat "$D/clock"; else command date "$@"; fi; }
podkop_build() { tick 14; jq '{outbounds: ([.sections[] | select(.type == "section") | .name as $s
    | (.options.urltest_proxy_links | to_entries[] | {tag: "\($s)-\(.key + 1)-out", server: (.value | split("#")[0])}), {tag: "\($s)-out"}])}' "$D/now.json" > "$1"; }
health_add() { jq . "$1" > "$2"; }
kill() { echo hup >> "$D/calls"; cp "$D/now.json" "$D/runs.json"; }
restart_podkop() { echo "restart $1" >> "$D/calls"; cp "$D/now.json" "$D/runs.json"; }
singbox_pid() { grep -q dead "$D/runs.json" || echo 42; }
proxies() { [ -n "$(singbox_pid)" ] || return 1
  jq -c '{proxies: ([.sections[] | select(.type == "section") | select(.options.urltest_proxy_links | tostring | contains("bad") | not)
    | .name as $s | "\($s)-out", (.options.urltest_proxy_links | keys[] | "\($s)-\(. + 1)-out")] | map({key: ., value: {}}) | from_entries)}' "$D/runs.json"; }
rulesets_dir() { echo "$D/rulesets"; }
select_server() { :; }
dns_ok() { [ ! -f "$D/nodns" ]; }
heal_wan() { [ ! -f "$D/linedown" ]; }
sleep() { :; }
event() { echo "$1 ${2:-}" >> "$D/events"; }
logger() { shift 2; echo "$*" >> "$D/log"; }
'''
NOTE = "the provider's line is down, DNS was not checked"


def _config(*links, **options):
    return {"sections": [{"name": "settings", "type": "settings", "anonymous": False, "options": {}},
                         {"name": "main", "type": "section", "anonymous": False,
                          "options": {"connection_type": "proxy", "proxy_config_type": "urltest", "urltest_proxy_links": list(links), **options}}]}


A, B = "vless://a@192.0.2.1:443#One", "vless://b@192.0.2.2:443#Two"


class Applier:
    def __init__(self, d, old):
        self.d, self.file = d, _agent_file(d)
        for name in ("old", "now", "runs"):
            (d / f"{name}.json").write_text(json.dumps(old))
        (d / "clock").write_text("1000")
        (d / "bin/sing-box").write_text("#!/bin/sh\n")
        (d / "bin/sing-box").chmod(0o755)
        self.sh('podkop_build "$D/sb.json"')

    def sh(self, body):
        p = subprocess.run(["sh", "-c", f'. "{self.file}"\n' + APPLY_STUBS + body, "sh", str(self.d)], capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr
        return p.stdout

    def apply(self, new):
        """-> the job as it ended, what happened to sing-box and podkop."""
        (self.d / "run/jobs/1.in").write_text(json.dumps({"config": new}))
        (self.d / "run/jobs/1.json").write_text('{"id":"1","kind":"apply","state":"queued"}')
        self.sh("run_apply 1")
        assert not (self.d / "etc/apply-pending").exists()
        return json.loads((self.d / "run/jobs/1.json").read_text()), _calls(self.d)

    def proven(self):
        return (self.d / "etc/last-good").exists()

    def flag(self, *names):
        for n in names:
            (self.d / n).write_text("")


def test_a_new_server_reloads_sing_box_and_the_job_says_so(tmp_path):
    a = Applier(tmp_path, _config(A))
    job, calls = a.apply(_config(A, B))
    assert (job["state"], job["hot"], job["reloaded"]) == ("applied", True, True) and calls == ["hup"] and a.proven()
    assert job["message"] == "applied without restarting podkop (only servers changed)"


def test_a_renamed_server_does_not_cut_any_connection(tmp_path):
    a = Applier(tmp_path, _config(A))
    job, calls = a.apply(_config(A.replace("#One", "#Uno")))
    assert (job["state"], job["hot"], job["reloaded"]) == ("applied", True, False)
    assert calls == [] and a.proven()


def test_a_domain_change_reloads_although_sing_boxs_config_is_the_same(tmp_path):
    # the rule's domains are in a rule-set file: sing-box reads it again only at a reload
    a = Applier(tmp_path, _config(A))
    job, calls = a.apply(_config(A, user_domain_list_type="text", user_domains_text="example.com"))
    assert job["state"] == "applied" and job["reloaded"] is True and calls == ["hup"]


def test_a_renamed_pinned_server_is_unpinned_with_a_reload_as_before(tmp_path):
    # the pin follows the link's text: without the reload the rule would stay on the
    # server with no pin to show for it
    a = Applier(tmp_path, _config(A, B))
    (tmp_path / "etc/pins").write_text(a.sh(f"printf 'main\\t%s\\n' \"$(link_md5 '{B}')\""))
    job, calls = a.apply(_config(A.replace("#One", "#Uno"), B))       # another server's name: the pin stays
    assert job["reloaded"] is False and calls == [] and (tmp_path / "etc/pins").read_text()
    (tmp_path / "old.json").write_text((tmp_path / "now.json").read_text())
    job, calls = a.apply(_config(A, B.replace("#Two", "#Dos")))
    assert job["reloaded"] is True and calls == ["hup"]
    assert "pin_dropped" in (tmp_path / "events").read_text() and not (tmp_path / "etc/pins").read_text()


def test_the_job_and_the_log_say_how_long_the_checks_took(tmp_path):
    a = Applier(tmp_path, _config(A))
    job, _ = a.apply(_config(A, B))
    assert job["seconds"] == {"validate": 12, "build": 14}
    assert "apply 1: settings checked in 12 s, config built in 14 s" in (tmp_path / "log").read_text().splitlines()


def test_servers_applied_while_the_line_is_down_stay_without_a_restart(tmp_path):
    a = Applier(tmp_path, _config(A))
    a.flag("nodns", "linedown")
    job, calls = a.apply(_config(A, B))
    assert job["state"] == "applied" and job["hot"] is True and calls == ["hup"]
    assert NOTE in job["message"] and job["message"].count("(") == 1        # apply.js reads what is in the brackets
    assert json.loads((tmp_path / "now.json").read_text()) == _config(A, B)
    assert not a.proven()                                                   # nothing showed that they work


def test_a_restart_while_the_line_is_down_is_not_undone(tmp_path):
    a = Applier(tmp_path, _config(A))
    a.flag("nodns", "linedown")
    job, calls = a.apply(_config(A, community_lists=["meta"]))
    assert job["state"] == "applied" and NOTE in job["message"] and calls == ["restart apply 1"] and not a.proven()


def test_no_dns_with_the_line_up_is_still_undone(tmp_path):
    a = Applier(tmp_path, _config(A))
    a.flag("nodns")
    job, calls = a.apply(_config(A, B))
    assert calls == ["hup", "restart apply 1", "restart revert 1"] and job["state"] == "failed"
    assert "DNS through the router does not answer" in job["message"]
    assert json.loads((tmp_path / "now.json").read_text()) == _config(A)


@pytest.mark.parametrize("link, why", [("vless://bad@192.0.2.3:443#X", "sing-box has no outbound main-out"),
                                       ("vless://dead@192.0.2.3:443#X", "sing-box is not running")])
def test_broken_settings_are_undone_with_the_line_down_too(tmp_path, link, why):
    a = Applier(tmp_path, _config(A))
    a.flag("nodns", "linedown")
    job, calls = a.apply(_config(A, link))
    assert calls == ["hup", "restart apply 1", "restart revert 1"]
    assert job["state"] == "reverted" and job["reason"] == why
    assert json.loads((tmp_path / "now.json").read_text()) == _config(A)


def test_the_watchdog_with_the_line_down_keeps_the_settings(tmp_path):
    a = Applier(tmp_path, _config(A))
    a.flag("nodns", "linedown")
    (tmp_path / "etc/last-good").write_text("older\n")
    (tmp_path / "etc/last-good.fp").write_text("other\n")
    a.sh("recover")
    calls = _calls(tmp_path)
    assert len(calls) == 1 and calls[0].startswith("restart recover")
    assert json.loads((tmp_path / "now.json").read_text()) == _config(A)


# --- podkop-engine upgraded without a reboot --------------------------------------------------

def _program(d, name, text, mtime=None):
    f = d / f"bin/{name}.new"
    f.write_text("#!/bin/sh\n" + text)
    f.chmod(0o755)
    if mtime:
        os.utime(f, (mtime, mtime))
    f.replace(d / f"bin/{name}")            # as a package manager does: another file under the name


def _engine(d, rev, mtime=None):
    _program(d, "sing-box", f'[ "$1" = version ] || exit 0\necho x >> "{d}/asked"\n'
                            f"echo 'sing-box version 1.12.0-pdk-r{rev}'\necho 'Features: tools.decode-link'\n", mtime)


def test_an_upgraded_engine_is_seen_although_its_file_is_older(tmp_path):
    f = _agent_file(tmp_path)
    env = dict(os.environ, PATH=f"{tmp_path}/bin:{os.environ['PATH']}")
    _program(tmp_path, "podkop", "echo 0.7.24\n")

    def static():
        p = subprocess.run(["sh", "-c", f'. "{f}"; static_json', str(f)], env=env, capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)
    _engine(tmp_path, 28)
    assert static()["engine_rev"] == 28 and static()["engine_rev"] == 28
    assert (tmp_path / "asked").read_text() == "x\n"                       # asked once, then from RAM
    _engine(tmp_path, 31, mtime=1_700_000_000)                              # a package's file has its build's date
    assert static()["engine_rev"] == 31 and static()["singbox"].endswith("r31")
    assert (tmp_path / "asked").read_text() == "x\nx\n"


def test_an_engine_upgraded_behind_a_link_is_seen(tmp_path):
    # /usr/bin/sing-box may be a link (the program on a USB drive): the link itself does not change
    f = _agent_file(tmp_path)
    env = dict(os.environ, PATH=f"{tmp_path}/bin:{os.environ['PATH']}")
    _program(tmp_path, "podkop", "echo 0.7.24\n")
    (tmp_path / "usb/bin").mkdir(parents=True)
    (tmp_path / "bin/sing-box").symlink_to(tmp_path / "usb/bin/sing-box")
    for rev in (28, 31):
        _engine(tmp_path / "usb", rev)
        p = subprocess.run(["sh", "-c", f'. "{f}"; static_json', str(f)], env=env, capture_output=True, text=True, timeout=30)
        assert json.loads(p.stdout)["engine_rev"] == rev, p.stderr


def test_status_tells_the_engines_release(tmp_path):
    f = _agent_file(tmp_path)
    p = subprocess.run(["sh", "-c", f'''. "{f}"
ubus() {{ echo '{{}}'; }}; uci() {{ :; }}; logread() {{ :; }}; config_json() {{ echo '{{"sections": []}}'; }}
static_json() {{ echo '{{"engine": true, "engine_rev": 31}}'; }}
cmd_status''', str(f)], capture_output=True, text=True, timeout=30)
    d = json.loads(p.stdout)["data"]
    assert d["engine"] is True and d["engine_rev"] == 31, p.stderr


# --- safe mode ----------------------------------------------------------------------------------

def test_safe_mode_refuses_a_server_switch(tmp_path):
    f = _agent_file(tmp_path, dispatch=True)
    (tmp_path / "etc/safe-mode").write_text("1\ttest\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    p = subprocess.run(["sh", str(f), "server-switch", "main"], input=SITE, env=env, capture_output=True, text=True, timeout=30)
    assert json.loads(p.stdout)["error"]["code"] == "safe_mode"


@pytest.mark.parametrize("safe", [True, False])
def test_devices_of_a_vpn_rule_are_saved_in_safe_mode_without_a_reload(tmp_path, safe):
    f = _agent_file(tmp_path)
    if safe:
        (tmp_path / "etc/safe-mode").write_text("1\ttest\n")
    p = subprocess.run(["sh", "-c", f'''. "{f}"
singbox_pid() {{ echo 42; }}; vpn_status() {{ echo '{{}}'; }}; hot_apply() {{ echo hot >> "{tmp_path}/calls"; }}
cmd_vpn set'''], input=json.dumps({"allow": {"work": ["192.0.2.10"]}}), capture_output=True, text=True, timeout=30)
    assert json.loads(p.stdout)["ok"] is True, p.stderr
    assert json.loads((tmp_path / "etc/vpn/allow").read_text()) == {"work": ["192.0.2.10"]}
    assert _calls(tmp_path) == ([] if safe else ["hot"])


def test_in_safe_mode_the_boot_copys_resolved_table_goes_once_sing_box_runs(tmp_path):
    f = _agent_file(tmp_path, reliability=True)
    (tmp_path / "etc/safe-mode").write_text("1\ttest\n")
    (tmp_path / "rtable").write_text("")            # loaded by podkop-guard at boot
    p = subprocess.run(["sh", "-c", f'''. "{f}"
D="{tmp_path}"
event() {{ :; }}; undo_interrupted() {{ :; }}; tidy() {{ :; }}; guard_watch() {{ :; }}
podkop_start_state() {{ echo 0; }}
guard_nft() {{ echo "$*" >> "$D/calls"; case "$1" in list) [ -f "$D/rtable" ] ;; delete) rm -f "$D/rtable" ;; esac; }}
# a round is 15 sleeps; sing-box runs from the third round, five rounds in all
n=0
sleep() {{ n=$((n + 1)); [ $n -lt 75 ] || exit 0; }}
singbox_pid() {{ [ $n -lt 40 ] || {{ [ -s "$D/calls" ] || echo "sing-box runs" >> "$D/calls"; echo 42; }}; }}
daemon'''], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert not (tmp_path / "rtable").exists()
    assert _calls(tmp_path) == ["sing-box runs", "list table inet podkop_agent_guard_r", "delete table inet podkop_agent_guard_r"]


def test_uninstall_removes_both_tables_of_the_kill_switch():
    text = (ROOT / "router/install.sh").read_text()
    part = text[text.index('\nif [ "$UNINSTALL" = 1 ]'):text.index('echo "podkop-agent removed')]
    assert "nft delete table inet podkop_agent_guard 2>/dev/null" in part
    assert "nft delete table inet podkop_agent_guard_r 2>/dev/null" in part


# --- the kill switch's resolved addresses ---------------------------------------------------------

NSLOOKUP = r'''
nslookup() { echo "$1 $2" >> "$D/asked"; [ ! -f "$D/noresolver" ] || return 1
  printf 'Server:\t\t%s\nAddress:\t%s:53\n\nNon-authoritative answer:\n' "$2" "$2"
  case "$1" in
    netflix.com) printf 'Name:\tnetflix.com\nAddress: 192.0.2.1\nName:\tnetflix.com\nAddress: 192.0.2.2\n\nName:\tnetflix.com\nAddress: 2001:db8::1\n' ;;
    fast.com) printf 'Name:\tfast.com\nAddress: 198.18.0.5\n' ;;
  esac; }
'''


def _resolver():
    text = AGENT.read_text()
    return NSLOOKUP + text[text.index("\nresolve_host() {"):text.index("# resolve: stdin")]


class Guarded(GuardRouter):
    def __init__(self, tmp):
        super().__init__(tmp)
        (tmp / "etc").mkdir(exist_ok=True)
        (tmp / "etc/strict").write_text("main\n")
        (tmp / "podkop.json").write_text(json.dumps(PODKOP))
        (tmp / "pid").write_text("123")
        # (the real functions, but their jobs in the foreground)
        rel = (ROOT / "router/reliability.sh").read_text()
        real = "".join(rel[rel.index(f"{f}() {{"):].split("\n}\n")[0] + "\n}\n" for f in ("guard_lists_start", "guard_resolve_start"))
        assert real.count("9>&- &\n") == 2
        real = real.replace("9>&- &\n", "9>&-\n")
        self.stubs = GUARD_STUBS + _resolver() + real

    def guard(self, body):
        return self.sh(self.stubs + body)

    def resolved(self):
        return (self.d / "run/guard/resolved").read_text().split()

    def age(self, name, minutes):
        f = self.d / "run/guard" / name
        t = f.stat().st_mtime - minutes * 60
        os.utime(f, (t, t))

    def asked(self):
        f = self.d / "asked"
        n = len(f.read_text().splitlines()) if f.exists() else 0
        f.unlink(missing_ok=True)
        return n


def test_all_addresses_of_a_name_are_kept_and_a_silent_round_keeps_them(tmp_path):
    r = Guarded(tmp_path)
    r.guard("guard_sync")
    assert r.resolved() == ["192.0.2.1", "192.0.2.2"] and r.asked()        # not podkop's fake one, not the IPv6 one
    # an hour later no resolver answers: the list stays, the next try comes in 10 minutes, not in an hour
    (tmp_path / "noresolver").write_text("")
    r.age("resolved", 61)
    r.guard("guard_sync")
    assert r.resolved() == ["192.0.2.1", "192.0.2.2"] and r.asked()
    r.guard("guard_sync")
    assert not r.asked()
    r.age("resolve.failed", 11)
    (tmp_path / "noresolver").unlink()
    r.guard("guard_sync")
    assert r.asked() and not (tmp_path / "run/guard/resolve.failed").exists()
    r.guard("guard_sync")
    assert not r.asked()


def test_the_boot_copy_gets_the_resolved_table_once(tmp_path):
    r = Guarded(tmp_path)
    copy = tmp_path / "etc/guard.nft"
    r.guard("guard_sync")
    r.guard("guard_sync")                           # (with the community list)
    (tmp_path / "noresolver").write_text("")
    (tmp_path / "run/guard/resolved").write_text("")
    copy.unlink()
    r.guard("guard_sync")                           # a kill switch just switched on: nothing resolved yet
    r.guard("guard_sync")
    assert "podkop_agent_guard_r" not in copy.read_text()
    (tmp_path / "run/guard/resolved").write_text("192.0.2.1\n")
    r.guard("guard_sync")
    assert "192.0.2.1" in copy.read_text()
    stamp = copy.stat().st_mtime_ns
    (tmp_path / "run/guard/resolved").write_text("192.0.2.9\n")
    r.guard("guard_sync")                           # other addresses: not written again (flash)
    assert "192.0.2.9" in (tmp_path / "run/guard/res.conf").read_text() and copy.stat().st_mtime_ns == stamp


# --- the lists copy's key --------------------------------------------------------------------------

def test_a_rule_without_lists_leaves_the_lists_copy_usable(tmp_path):
    r = ListsRouter(tmp_path)
    r.set("podkop_subnets", SUBNETS)
    r.log(START.format(t="00:13:00"), OK.format(t="00:13:20"))
    r.run("lists_round")
    key = r.state()["copy"]["key"]
    assert r.state()["key"] == key
    rule = {"name": "own", "type": "section", "options": {"connection_type": "proxy", "user_domains": ["example.com"],
                                                          "user_subnet_list_type": "disabled", "community_lists": []}}
    (tmp_path / "config.json").write_text(json.dumps({"sections": LISTS_CFG["sections"] + [rule]}))
    r.run("lists_round")
    assert r.state()["key"] == key
    # a rule with subnets of its own is in the sets: another key
    rule["options"].update(user_subnet_list_type="dynamic", user_subnets=["192.0.2.0/24"])
    (tmp_path / "config.json").write_text(json.dumps({"sections": LISTS_CFG["sections"] + [rule]}))
    r.run("lists_round")
    assert r.state()["key"] != key


# --- the apply dialog -------------------------------------------------------------------------------

@pytest.mark.parametrize("reloaded", [True, False])
def test_the_dialog_says_that_connections_were_cut_only_when_they_were(tmp_path, reloaded):
    pytest.importorskip("playwright.sync_api")
    import copy

    from playwright.sync_api import sync_playwright
    from podkop_manager.db import DB
    from podkop_manager.hub import Hub
    from test_browser import OnlineAgent, _serve

    class Applying(OnlineAgent):
        async def call(self, name, *args, payload=None, **kwargs):
            if name == "apply":
                return {"job": "1-1"}
            if name == "job":
                return {"state": "applied", "hot": True, "reloaded": reloaded,
                        "message": "applied without restarting podkop (only servers changed)" + ("" if reloaded else f"; {NOTE}")}
            return await super().call(name, *args, payload=payload, **kwargs)

    class ApplyHub(Hub):
        def _start_router(self, row):
            rt = super()._start_router(row)
            rt.agent = Applying()
            return rt

    db = DB(tmp_path / "m.db")
    db.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    draft = copy.deepcopy(OnlineAgent.config)
    draft["sections"][1]["options"]["user_domains"] = ["a.example", "b.example"]
    db.set_draft(1, draft, "fp1")
    srv, t, base = _serve(ApplyHub(db, tmp_path / "id_ed25519", ROOT), db)
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
            page = browser.new_page()
            page.goto(f"{base}/login")
            page.fill("#user", "admin")
            page.fill("#pw", "secret-pass")
            page.click("button[type=submit]")
            page.wait_for_selector("#side a")
            page.goto(f"{base}/#/r/1/rules")
            page.locator("text=Review and apply").first.dispatch_event("click")
            page.wait_for_selector("text=podkop accepts these settings")
            page.click(".dialog-foot >> text=Apply")
            page.wait_for_selector(".result.ok")
            text = page.locator(".result.ok").inner_text()
            assert text == "Applied without restarting podkop: only servers changed." + (
                " Open connections were cut once; apps reconnect." if reloaded else " The provider's line is down, so DNS was not checked.")
            # and so does the events list (an older agent does not say: it always reloaded)
            said = page.evaluate("async (d) => (await import('/static/model.js')).EVENT_TEXT.applied(d)", {"hot": True, "restarted": True, "reloaded": reloaded})
            assert ("reloaded them" in said) == reloaded
            browser.close()
    finally:
        srv.should_exit = True
        t.join(timeout=10)
