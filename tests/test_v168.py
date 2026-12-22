"""1.68.0: the log summary, wpad lookups as unimportant lines, the evening probe."""
import asyncio
import datetime as dt

from podkop_manager import configs, podkop, reliability

LINE = ("Sat Dec 12 19:01:0{s} 2026 daemon.err sing-box[1]: ERROR[1] connection: open connection to x{s}.example:443 using "
        "outbound/urltest[main-urltest-out]: outbound/vless[{t}]: context deadline exceeded | request destination=x{s}.example:443")
UDP = ("Sat Dec 12 19:13:06 2026 daemon.err sing-box[1]: ERROR[1] connection: listen packet connection using  using "
       "outbound/urltest[main-urltest-out]: outbound/vless[main-3-out]: context deadline exceeded | request outbound=main-urltest-out")
DNS = ("Sat Dec 12 18:30:00 2026 daemon.err sing-box[1]: WARN[1] dns: provider DNS does not answer for server dns-server "
       "(context deadline exceeded), no fallback for it for 1m0s")


def test_log_summary_counts_failures_per_server_and_hour():
    t0 = 1_797_000_000 // 3600 * 3600
    rows = [{"t": t0 + i, "line": LINE.format(s=i, t="main-4-out")} for i in range(5)]
    rows += [{"t": t0 + 3600 + i, "line": UDP} for i in range(2)] + [{"t": t0 + 3600, "line": LINE.format(s=1, t="main-3-out")}]
    rows += [{"t": t0, "line": DNS}, {"t": t0, "line": "Sat Dec 12 19:00:00 2026 user.notice podkop: [info] nothing"}]
    s = reliability.log_summary(rows, {"main-4-out": "Four"}, {"main": 3})
    assert [(x["tag"], x["name"], x["failures"], x["udp"]) for x in s["servers"]] == [("main-4-out", "Four", 5, 0),
                                                                                    ("main-3-out", "main-3-out", 3, 2)]
    assert s["servers"][0]["hours"] == {t0: 5} and s["worst_hour"] == {"t": t0, "failures": 5}
    assert s["dns_names"] == {} and s["dns_provider_silent"] == 1 and s["switches"] == {"main": 3}
    assert reliability.log_summary([], {}, {})["worst_hour"] is None


def test_wpad_lookups_are_unimportant_lines():
    line = ("Sat Dec 12 19:00:00 2026 daemon.err sing-box[1]: ERROR[1] [1 5ms] connection: open connection to wpad.corp.example:80 "
            "using outbound/direct[direct-out]: lookup wpad.corp.example: empty result | request destination=wpad.corp.example:80")
    assert podkop.parse_log(line)["level"] == "noise"
    assert podkop.parse_log(line.replace("wpad.", "www."))["level"] == "error"


def test_the_evening_probe_runs_on_its_own_time(tmp_path):
    from test_schedule import _hub
    db, hub, rt, rid = _hub(tmp_path)
    db.set_probe_settings(rid, schedule="03:00", schedule2="19:30")
    tries = []

    async def start_probe(r, trigger="manual"):
        tries.append(trigger)
        return 1
    hub.start_probe = start_probe
    asyncio.run(hub._maybe_nightly(rid, dt.datetime(2026, 12, 12, 3, 5)))
    asyncio.run(hub._maybe_nightly(rid, dt.datetime(2026, 12, 12, 19, 35)))
    asyncio.run(hub._maybe_nightly(rid, dt.datetime(2026, 12, 12, 19, 40)))      # once a day each
    assert tries == ["schedule", "schedule"]
    ps = db.probe_settings(rid)
    assert ps["last_run_day"] == ps["last_run_day2"] == "2026-12-12"
    # a config file carries it
    cfg = {"sections": [{"name": "main", "type": "section", "options": {}}]}
    assert configs.check_router({"probe": {"schedule2": "19:30"}}, cfg)["probe"] == {"schedule2": "19:30"}


def test_log_summary_api(tmp_path):
    from test_web import H, client
    with client(tmp_path, with_router=True) as c:
        c.post("/login", data={"user": "admin", "password": "secret-pass"})
        for i in range(3):
            c.db.add_log(1, LINE.format(s=i, t="main-4-out"), "sing-box", "error")
        c.db.add_log(1, DNS, "sing-box", "warn")
        c.db.add_switch(1, "main", "main-1-out", "main-2-out", "urltest")
        r = c.get("/api/routers/1/logs/summary", headers=H)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["servers"][0]["failures"] == 3 and d["dns_provider_silent"] == 1 and d["switches"] == {"main": 1} and d["lines"] == 4
