"""1.70.0 (agent 0.39.0, manager 0.57.0): the router's load over time."""
import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest

from podkop_manager import routerload
from podkop_manager.db import DB

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "router/podkop-agent"
REPLY = "reply() { printf '%s\\n' \"$1\"; exit 0; }\n"
DF = "df() { printf 'Filesystem 1K-blocks Used Available Use%% Mounted on\\n/dev/ubi0_2 90000 40000 50000 44%% /overlay\\ntmpfs 250000 10000 240000 4%% /tmp\\n'; }\n"


def _stat(pid, name, user, system, start, pages):
    return f"{pid} ({name}) S 1 1 1 0 -1 4194304 1 0 0 0 {user} {system} 0 0 20 0 9 0 {start} 1000000 {pages} 18446744073709551615 1 1\n"


def _agent(tmp_path, dirs=()):
    """The agent's "load" on a made-up /proc and /sys."""
    code = subprocess.run(["sed", "-n", "/^cmd_load() {/,/^}/p", str(AGENT)], capture_output=True, text=True, check=True).stdout
    for d in ("/proc/", "/sys/class/", "/tmp/sysinfo/"):
        code = code.replace(d, f"{tmp_path}{d}")
    p = subprocess.run(["sh", "-uc", REPLY + DF + code + "cmd_load"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and not p.stderr, p.stderr
    return json.loads(p.stdout)


@pytest.fixture
def proc(tmp_path):
    def write(name, text):
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    write("tmp/sysinfo/model", 'Router "X" 3000\n')
    write("proc/uptime", "1000.50 3000.00\n")
    write("proc/loadavg", "0.52 0.40 0.31 1/120 4242\n")
    write("proc/stat", "cpu  100 0 50 800 10 0 40 0 0 0\ncpu0 60 0 30 380 5 0 25 0 0 0\ncpu1 40 0 20 420 5 0 15 0 0 0\nintr 5\n")
    write("proc/meminfo", "MemTotal:         500000 kB\nMemFree:          100000 kB\nMemAvailable:     200000 kB\n")
    write("proc/net/route", "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\nwwan0\t00000000\t0\t3\t0\t0\t20\t00000000\n"
          "eth1\t00000000\t0\t3\t0\t0\t0\t00000000\nbr-lan\t0001A8C0\t0\t1\t0\t0\t0\t00FFFFFF\n")
    write("proc/net/dev", "Inter-|   Receive\n face |bytes    packets\n  eth1: 98765432109876 5 0 0 0 0 0 0 12345678901 6 0 0 0 0 0 0\n"
          " pkvpn:500 5 0 0 0 0 0 0 700 6 0 0 0 0 0 0\nbr-lan: 1 5 0 0 0 0 0 0 2 6 0 0 0 0 0 0\n")
    write("proc/sys/net/netfilter/nf_conntrack_count", "321\n")
    write("sys/class/thermal/thermal_zone0/temp", "61500\n")
    write("proc/1/stat", _stat(1, "procd", 5, 5, 1, 300))
    write("proc/2/stat", _stat(2, "kthreadd", 0, 0, 1, 0))
    write("proc/77/stat", _stat(77, "sing-box", 300, 100, 5000, 12800))
    write("proc/88/stat", _stat(88, 'a) S "b (c', 7, 0, 6000, 10))
    return write


def test_the_agent_reads_the_counters(tmp_path, proc):
    d = _agent(tmp_path)
    assert d["model"] == "Router X 3000" and d["uptime"] == 1000.5 and d["load"] == [0.52, 0.4, 0.31]
    assert d["cpu"] == [[100, 0, 50, 800, 10, 0, 40, 0], [60, 0, 30, 380, 5, 0, 25, 0], [40, 0, 20, 420, 5, 0, 15, 0]]
    assert d["mem"] == {"total": 500000, "available": 200000} and d["connections"] == 321 and d["temp"] == [61500]
    # the default route with the lowest metric; counters over 32 bits come through whole
    assert d["net"] == {"wan": {"dev": "eth1", "rx": 98765432109876, "tx": 12345678901}, "vpn": {"dev": "pkvpn", "rx": 500, "tx": 700}}
    assert d["disk"] == {"flash": [90000, 50000], "tmp": [250000, 240000]}
    assert sorted(d["procs"]) == [[1, 1, "procd", 10, 300], [77, 5000, "sing-box", 400, 12800], [88, 6000, "a__S__b__c", 7, 10]]


def test_the_agent_answers_without_sensors_route_or_conntrack(tmp_path, proc):
    for f in ("sys/class/thermal/thermal_zone0/temp", "proc/sys/net/netfilter/nf_conntrack_count", "tmp/sysinfo/model"):
        (tmp_path / f).unlink()
    (tmp_path / "proc/net/route").write_text("Iface\tDestination\n")
    d = _agent(tmp_path)
    assert d["temp"] == [] and d["connections"] is None and d["model"] == "" and list(d["net"]) == ["vpn"]


def _counters(uptime=1000.0, busy=0, idle=0, core0=0, sb=0, sb_start=5, rx=0, dev="eth1", **more):
    """After `busy` + `idle` ticks on two cores; core0: its part of the busy ones."""
    half = (busy + idle) // 2
    return {"uptime": uptime, "load": [1.5, 1, 1], "connections": 10, "temp": [55000, 0],
            "cpu": [[busy, 0, 0, idle, 0, 0, 0, 0], [core0, 0, 0, half - core0, 0, 0, 0, 0], [busy - core0, 0, 0, half - busy + core0, 0, 0, 0, 0]],
            "mem": {"total": 512000, "available": 204800}, "net": {"wan": {"dev": dev, "rx": rx, "tx": 0}},
            "disk": {"flash": [90000, 51200], "tmp": [250000, 240000]}, "procs": [[7, sb_start, "sing-box", sb, 5120], [1, 1, "procd", 10, 1]], **more}


def test_a_sample_is_what_happened_between_two_answers():
    a, b = _counters(), _counters(uptime=1060.0, busy=6000, idle=6000, core0=5700, sb=4800, rx=750_000_000)
    r = routerload.sample(a, b, 60)
    assert (r["seconds"], r["cpu"], r["core"], r["singbox_cpu"]) == (60, 50, 95, 40)
    assert (r["wan_down"], r["wan_up"], r["vpn_down"]) == (100, 0, None)
    assert (r["mem_total"], r["mem_used"], r["singbox_mem"], r["flash_free"], r["temp"], r["load1"]) == (500, 300, 20, 50, 55, 1.5)
    assert json.loads(r["top"]) == [["sing-box", 40.0]]


def test_answers_that_do_not_follow_each_other_give_no_sample():
    a = _counters(uptime=1000.0, busy=500, idle=500, core0=250)
    b = _counters(uptime=1060.0, busy=600, idle=600, core0=300)
    assert routerload.sample(None, b, 60) is None
    assert routerload.sample(b, a, 60) is None                                       # a reboot
    assert routerload.sample(a, dict(b, uptime=2000.0), 60) is None                  # the router was away
    assert routerload.sample(a, dict(b, cpu=b["cpu"][:2]), 60) is None


def test_a_restarted_program_and_another_line_do_not_give_wild_numbers():
    a = _counters(sb=9000, rx=5_000_000)
    b = _counters(uptime=1060.0, busy=6000, idle=6000, core0=3000, sb=120, sb_start=9, rx=100)
    r = routerload.sample(a, b, 60)
    assert r["singbox_cpu"] == 1 and r["wan_down"] is None                           # the new process's own ticks only
    assert routerload.sample(a, dict(b, net={"wan": {"dev": "wwan0", "rx": 10 ** 12, "tx": 10 ** 12}}), 60)["wan_down"] is None


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "m.db")
    d.add_router("home", "192.0.2.1", 22, "ssh-ed25519 AAAA host")
    return d


def _fill(db, now, n=120, every=60):
    a, total = _counters(), 0
    for i in range(n):
        busy = 11880 if i == n - 10 else 1200
        total += busy
        idle = 12000 * (i + 1) - total
        b = _counters(uptime=1000.0 + 60 * (i + 1), busy=total, idle=idle, core0=total // 2, sb=total // 2, rx=(i + 1) * 7_500_000)
        db.add_load(1, now - every * (n - i - 1), routerload.sample(a, b, 60))
        a = b


def test_points_keep_the_peaks_and_old_samples_go(db):
    now = time.time()
    _fill(db, now)
    pts = db.load_points(1, now - 7200, 600)
    assert 11 <= len(pts) <= 13 and max(p["cpu"] for p in pts) == 99 and pts[0]["cpu"] == 10
    s = db.load_summary(1, now - 7200)
    assert s["full"] == 60 and s["max"]["cpu"] == 99 and s["busiest"]["cpu"] == 99 and s["last"]["cpu"] == 10
    assert abs(s["avg"]["cpu"] - 10.7) < 0.1 and s["busiest"]["top"][0][0] == "sing-box"
    db.x("UPDATE load SET t = t - ? WHERE cpu > 90", 15 * 86400)
    db.prune()
    assert len(db.load_rows(1, 0)) == 119
    db.delete_router(1)
    assert db.load_rows(1, 0) == []


def test_csv_has_a_line_per_sample(db):
    _fill(db, time.time(), 3)
    lines = routerload.to_csv(db.load_rows(1, 0)).splitlines()
    assert len(lines) == 4 and lines[0].startswith("time,seconds (s),cpu (%)") and "sing-box=" in lines[1]


@pytest.mark.parametrize("bad", [{"interval": 7}, {"interval": True}, {"interval": "60"}, {"x": 1}, []])
def test_settings_are_checked(bad):
    with pytest.raises(ValueError):
        routerload.settings(bad)


def test_the_hub_samples_and_the_pages_read_it(db, tmp_path):
    from fastapi.testclient import TestClient
    from podkop_manager.hub import Hub, RouterRuntime
    from podkop_manager.web import create_app

    class Agent:
        answers = [_counters(), _counters(uptime=1060.0, busy=6000, idle=6000, core0=3000, sb=600)]

        async def call(self, name, **kwargs):
            assert name == "load"
            return self.answers.pop(0)

    hub = Hub(db, tmp_path / "id_ed25519", ROOT)
    rt = RouterRuntime(db.router(1), hub.key)
    rt.agent, rt.online, rt.status = Agent(), True, {"agent": {"capabilities": ["load"]}}

    async def go():
        await hub.read_load(rt, 60)
        assert db.load_rows(1, 0) == []          # the first answer has nothing to compare with
        await hub.read_load(rt, 60)
    asyncio.run(go())
    hub.routers[1] = rt
    c = TestClient(create_app(db, hub, "ssh-ed25519 AAAA test", "secret-pass"))
    assert c.get("/api/routers/1/load").status_code == 401
    c.post("/login", data={"user": "admin", "password": "secret-pass"})
    d = c.get("/api/routers/1/load?hours=1").json()
    assert d["supported"] and d["cores"] == 2 and d["summary"]["samples"] == 1 and d["points"][0]["cpu"] == 50
    assert c.get("/api/routers/1/load?hours=5").status_code == 400
    assert c.get("/api/routers/1/load.csv?hours=1").text.count("\n") == 2
    hdr = {"X-Podkop-Manager": "1"}
    assert c.put("/api/routers/1/load", json={"interval": 7}, headers=hdr).status_code == 400
    assert c.put("/api/routers/1/load", json={"interval": 10}, headers=hdr).json() == {"interval": 10} and rt.load_wake.is_set()
