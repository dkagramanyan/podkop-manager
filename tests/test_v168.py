"""1.68.0: wpad lookups as unimportant lines, the evening probe."""
import asyncio
import datetime as dt

from podkop_manager import configs, podkop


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
