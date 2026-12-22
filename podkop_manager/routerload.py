"""The router's load over time: CPU, memory, traffic, connections (agent 0.39).

The agent's "load" only reads counters that grow since the router's start
(CPU ticks, bytes, each program's CPU ticks). Two answers in a row give what
happened between them, so a sample is the average over the whole interval,
not a glance at one moment, and nothing is kept on the router.
"""
from __future__ import annotations

import csv
import io
import json
import time

DEFAULTS = {"interval": 60}
INTERVALS = (0, 10, 30, 60, 300)     # s between two samples; 0 = off
HOURS = (1, 6, 24, 168, 336)
POINTS = 240             # at most this many points in a chart
KEEP_DAYS = 14
FULL_CPU = 90            # % of the whole CPU ...
FULL_CORE = 95           # ... or of one core: the CPU is the limit
TOP = 5                  # programs kept with a sample
PAGE_KIB = 4

# the columns of the table "load", with the unit for the CSV file
COLUMNS = {
    "seconds": "s", "cpu": "%", "core": "% of the busiest core", "softirq": "%", "singbox_cpu": "%", "load1": "",
    "mem_total": "MiB", "mem_used": "MiB", "singbox_mem": "MiB", "wan_down": "Mbit/s", "wan_up": "Mbit/s",
    "vpn_down": "Mbit/s", "vpn_up": "Mbit/s", "connections": "", "temp": "C", "flash_free": "MiB", "tmp_used": "MiB",
}


def settings(value: dict) -> dict:
    """Checked settings: {interval}; raises ValueError."""
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("unknown load setting")
    out = dict(DEFAULTS, **value)
    if out["interval"] not in INTERVALS or isinstance(out["interval"], bool):
        raise ValueError(f"interval must be one of {', '.join(map(str, INTERVALS))} seconds")
    return out


def _shares(old: list, new: list) -> dict | None:
    """/proc/stat's user nice system idle iowait irq softirq steal, twice -> % busy and % softirq."""
    d = [b - a for a, b in zip(old, new)]
    total = sum(d)
    if total <= 0 or min(d[:3]) < 0:
        return None
    return {"busy": max(0.0, 100 * (total - d[3] - d[4]) / total), "softirq": max(0.0, 100 * (d[5] + d[6]) / total), "ticks": total}


def sample(old: dict | None, new: dict, interval: int) -> dict | None:
    """What happened between two answers of the agent, as a row of the table;
    None when they do not follow each other (the first one, a reboot, a long gap)."""
    if not old:
        return None
    seconds = float(new["uptime"]) - float(old["uptime"])
    if seconds <= 0 or seconds > 3 * interval + 60 or len(old["cpu"]) != len(new["cpu"]):
        return None
    cpu = _shares(old["cpu"][0], new["cpu"][0])
    if not cpu:
        return None
    cores = [s["busy"] for a, b in zip(old["cpu"][1:], new["cpu"][1:]) if (s := _shares(a, b))]

    # programs: a pid may be used again, so it counts with its start time
    before = {(p[0], p[1]): p[3] for p in old["procs"]}
    ticks: dict[str, int] = {}
    singbox = 0
    for pid, start, name, used, pages in new["procs"]:
        ticks[name] = ticks.get(name, 0) + max(0, used - before.get((pid, start), 0))
        singbox += pages * PAGE_KIB if name == "sing-box" else 0
    share = {n: round(100 * v / cpu["ticks"], 1) for n, v in ticks.items()}
    top = sorted(((n, v) for n, v in share.items() if v > 0), key=lambda x: -x[1])[:TOP]

    def mbit(dev: str, way: str) -> float | None:
        a, b = old["net"].get(dev), new["net"].get(dev)
        # another device (the line came back on another one) or a counter that began again
        if not a or not b or a["dev"] != b["dev"] or b[way] < a[way]:
            return None
        return round((b[way] - a[way]) * 8 / seconds / 1e6, 2)

    mem, disk = new["mem"], new.get("disk") or {}
    temps = [t / 1000 if t >= 1000 else t for t in new.get("temp") or []]
    temps = [t for t in temps if 0 < t < 150]
    return {
        "seconds": round(seconds, 1), "cpu": round(cpu["busy"], 1), "core": round(max(cores, default=cpu["busy"]), 1),
        "softirq": round(cpu["softirq"], 1), "singbox_cpu": share.get("sing-box", 0.0), "load1": new["load"][0],
        "mem_total": round(mem["total"] / 1024), "mem_used": round((mem["total"] - mem["available"]) / 1024),
        "singbox_mem": round(singbox / 1024), "wan_down": mbit("wan", "rx"), "wan_up": mbit("wan", "tx"),
        "vpn_down": mbit("vpn", "rx"), "vpn_up": mbit("vpn", "tx"), "connections": new.get("connections"),
        "temp": round(max(temps), 1) if temps else None,
        "flash_free": round(disk["flash"][1] / 1024, 1) if disk.get("flash") else None,
        "tmp_used": round((disk["tmp"][0] - disk["tmp"][1]) / 1024, 1) if disk.get("tmp") else None,
        "top": json.dumps(top),
    }


def step(hours: int, interval: int) -> int:
    """Seconds per point of a chart over this many hours."""
    return max(interval or DEFAULTS["interval"], hours * 3600 // POINTS)


def to_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["time", *(f"{c} ({u})" if u else c for c, u in COLUMNS.items()), "programs (% of the CPU)"])
    for r in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S%z", time.localtime(r["t"])), *("" if r[c] is None else r[c] for c in COLUMNS),
                    " ".join(f"{n}={v}" for n, v in json.loads(r["top"]))])
    return out.getvalue()
