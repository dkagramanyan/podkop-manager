"""The manager's core: one runtime per router (status polling, the agent's
live event stream, apply jobs, probe runs, key usage and traffic), the
nightly probe schedule, and fan-out of live updates to the browsers."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime as dt
import json
import logging
import hashlib
import io
import os
import platform
import re
import shutil
import tarfile
import time
import urllib.request
from pathlib import Path

from . import backup, configs, notify, podkop, usage, reliability, routerload, sites
from .agent import AGENT_FILES, Agent, AgentError, check_forward, connection_support, require_connection_support
from .db import DB

log = logging.getLogger("podkop_manager")

FINAL_JOB_STATES = {"applied", "saved", "unchanged", "rejected", "reverted", "failed"}
OK_JOB_STATES = {"applied", "saved", "unchanged"}
# events shown next to the router's name until something newer happens
ALERT_EVENTS = ("reverted", "revert_failed", "apply_interrupted", "group_down", "schedule_failed", "change_not_applied",
                "probe_failed", "probe_not_started", "clash_api_silent", "vpn_down", "agent_stuck", "safe_mode", "fds_high",
                "settings_failed", "server_down")
# the event that ends an alert
ALERT_ENDS = {"group_down": "group_recovered", "vpn_down": "vpn_up", "safe_mode": "safe_mode_off", "server_down": "server_up",
              "agent_stuck": "agent_ok", "fds_high": "fds_ok"}
OFFLINE_SECONDS = 300    # a router the manager cannot reach for this long is reported
WAKE_GAP = 5             # seconds at least between two status calls woken by events
LISTS_RESEND = 300       # s before this manager's copy of the IP lists is sent to a router again
NOTIFY_KEEP = 2 * 86400  # a late alert older than this is not sent any more
POLL_SECONDS = 30        # a router's status while someone has the web interface open ...
POLL_IDLE_SECONDS = 120  # ... and while nobody looks (its events still come at once, on their own stream)
CALM_CHECKS = 5          # connection checks that found nothing wrong run this many times less often
FDS_HIGH, FDS_OK = 0.6, 0.4  # sing-box's open files against its limit: reported above, calm again below
FILL_DELAY = 3           # s after the log stream starts: the lines it missed are looked for
FILL_GAP = 60            # s at least between two such looks: a stream that breaks again and again is no load on the router
FILL_TRIES = 3           # ... and so many of them when the router's buffer cannot be read
CLOCK_OFF = 60           # s: a router's clock this far off is a wrong clock, less is the time its answer took
STUCK_SECONDS = 300      # the router's watchdog (podkop-agent daemon) gave no sign of life for this long
TRAFFIC_SECONDS = 60     # the router's traffic per server
EXIT_SECONDS = 3600      # a section's exit IP is looked up again after this long
EXIT_RETRY_SECONDS = 600     # ... or this long after the lookup failed
USAGE_SECONDS = 600      # the providers' numbers, read through the router
# the programs podkop-probe needs to test servers on this server: busybox's
# sh and tools first (as on a router), then podkop-engine-full's sing-box
PROBE_PATH = os.environ.get("PODKOP_MANAGER_PROBE_PATH") or os.environ.get("PATH", "")
PROBE_SECONDS = 3 * 3600
BACKUP_SECONDS = 86400   # a copy of everything in the data folder this often
SCHEDULE_GRACE = 3600   # a scheduled change waits this long for a router that is away or busy
HEAL_PROBE_SECONDS = 1800    # self-heal starts at most one probe per router in this time
HEAL_LINKS = 5               # servers of earlier versions lent to a group that is down
HEAL_RETRY_SECONDS = 10      # the router was busy reloading: try again after this
STALE_PICKS = 86400          # a loaded config takes the last probe's servers only if it is this recent
LOW_MEM_MB = 60              # a router with less free memory tests its servers on the manager
# podkop-engine-full's sing-box (static, with the SSH outbound) for probes run
# here: downloaded once, when asked for, into the data folder (bin/)
ENGINE_VERSION = "1.13.21-r14"
ENGINE_FILES = {   # machine -> (package arch, SHA-256 of the .ipk)
    "x86_64": ("x86_64", "7e23ea61e0ce0a58f101706a9bbd3badeea804af165ba12d714cc8c97b753d9d"),
    "aarch64": ("aarch64_generic", "275e42156a1e36b71310729b6b5557bb2e91aa3c61a68a4f50eb4c61c9ecb7d9"),
}
ENGINE_FILES["amd64"], ENGINE_FILES["arm64"] = ENGINE_FILES["x86_64"], ENGINE_FILES["aarch64"]


def fetch_engine(dest: Path, machine: str = "") -> None:
    """Downloads podkop-engine-full, checks it and puts its sing-box at dest."""
    arch, sha = ENGINE_FILES.get(machine or platform.machine(), (None, None))
    if not arch:
        raise ValueError(f"podkop-engine has no build for {machine or platform.machine()}")
    url = (f"https://github.com/FiyeroT/podkop-engine/releases/download/v{ENGINE_VERSION}/"
           f"podkop-engine-full_{ENGINE_VERSION}_openwrt_{arch}.ipk")
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("the downloaded podkop-engine is not the expected file")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as ipk:
        inner = ipk.extractfile("./data.tar.gz").read()
    with tarfile.open(fileobj=io.BytesIO(inner), mode="r:gz") as pkg:
        binary = pkg.extractfile("./usr/bin/sing-box").read()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".new")
    tmp.write_bytes(binary)
    os.chmod(tmp, 0o755)
    os.replace(tmp, dest)


def _utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _list(v) -> list:
    """A UCI option as a list: one value or a list."""
    return v if isinstance(v, list) else [v] if v else []


def ends_alert(alert: str | None, etype: str, data: dict) -> bool:
    """Is the alert over with this event? (A VPN switched off while it is down sends no vpn_up.)"""
    return ALERT_ENDS.get(alert) == etype or (alert == "vpn_down" and etype == "vpn" and data.get("enabled") is False)


def manager_minutes(router_minutes: int, utc_offset: str) -> int:
    """A time of day on the router's clock (minutes; its UTC offset like
    "+0300") on the manager's clock. Unknown offset: the same clock."""
    try:
        sign = -1 if utc_offset[0] == "-" else 1
        router_off = sign * (int(utc_offset[1:3]) * 60 + int(utc_offset[3:5]))
    except (IndexError, ValueError):
        return router_minutes
    here = (time.localtime().tm_gmtoff or 0) // 60
    return (router_minutes - router_off + here) % 1440


class RouterRuntime:
    def __init__(self, row: dict, key: Path):
        self.id = row["id"]
        self.row = row
        self.agent = Agent(row["host"], row["port"], row["host_key"], key)
        self.status: dict | None = None
        self.proxies: dict | None = None
        self.names: dict = {}
        self.names_fp = ""
        self.request_logs = podkop.RequestLogContext()
        self.fill_task: asyncio.Task | None = None      # looks for the lines the log stream missed
        self.fill_next = 0.0               # not before this time (monotonic)
        self.filled: collections.Counter = collections.Counter()    # those stored by it
        self.config: dict | None = None    # the last config-get
        self.draft: dict | None = None     # summary of the unapplied draft
        self.alert: dict | None = None     # the last change undone on the router
        self.stuck_told = False            # "agent_stuck" was reported
        self.fds_told = False              # "fds_high" was reported
        self.usage: dict = {"pct": None, "alerts": []}   # daily limits, for the menu and Overview
        self.online = False
        self.error = ""
        self.down_since: float | None = None
        self.checked = 0.0
        self.tasks: list[asyncio.Task] = []
        self.wake = asyncio.Event()
        self.move_retry = 0.0              # when to try a failed usage move again
        self.exits: dict = {}              # section -> {server, ip, country, city, org, t} or {server, error, t}
        self.exit_task: asyncio.Task | None = None
        self.exit_ip = True                # False for an agent before 0.3.2 (no exit-ip)
        self.exit_batch = True             # False for an agent before 0.10 (no exit-ips)
        self.moving = False                 # a move of rules for the traffic limit is under way
        self.local_probe: dict | None = None    # the last probe run on this server: state, times, folder
        self.connection_check: dict = {}
        self.connection_lock = asyncio.Lock()
        self.check_cursor = 0
        self.last_payload = 0.0
        self.heal_lock = asyncio.Lock()     # its down groups are healed one at a time
        self.upgrade: asyncio.Task | None = None    # the agent update being followed
        self.heal_sections: set[str] = set()        # rules the next self-heal probe is for
        self.offline_told = False                   # "router_offline" was reported for this outage
        self.probe_cache: tuple | None = None       # (time, the router's probe-status)
        self.scheduled: list = []                   # changes waiting for their time: {id, due, note, changes}
        self.undone: dict | None = None             # the last change from the web that did not stay: {version, state, message, t}
        self.sites: dict = {}                       # the last site check: {t, interval, rules: {rule: verdict}} or {error, t}
        self.site_wake = asyncio.Event()            # its settings changed: check now
        self.site_fails: dict[str, int] = {}        # rule -> site checks in a row that failed through its servers (its sites, or a segment's)
        self.recent_bad: dict[str, float] = {}      # sing-box tag -> its last burst of errors
        self.rule_bursts: dict[str, list] = {}      # rule -> [(time, tag)] bursts on its servers
        self.degraded_at: dict[str, float] = {}     # rule -> its last group_degraded event
        self.not_moved_at: dict[str, float] = {}    # rule -> its last server_not_moved event
        self.site_skip: dict[str, set] = {}         # rule -> auto-picked sites that failed by themselves (not tried again)
        self.site_alone: dict[tuple, int] = {}      # (rule, site) -> rounds in a row it failed by itself
        self.server_errors: dict[str, list] = {}    # server -> times of its timeouts in sing-box's log, with the destination
        self.switch_after: dict[str, float] = {}    # rule -> no switch try before this time
        self.none_sites: dict[tuple[str, str], float] = {}  # (rule, a segment's site no server opened) -> not tested again before
        self.hold_after: dict[str, float] = {}      # rule -> no try to hold it again before this time
        self.burst_at: dict[str, float] = {}        # server_key -> when its last burst of errors was counted
        self.site_bad_since: dict[str, float] = {}  # rule -> since when none of its sites opened (1.69)
        self.restart_spent: set[str] = set()        # rules a restart did not bring back (none again until they work)
        self.site_ok_seen: set[str] = set()         # rules whose sites opened since this manager started
        self.lists_busy = False                     # the IP lists' copy is being read or sent (1.69)
        self.lists_sent = 0.0                       # when this manager's copy was last sent
        self.lists_copy: dict | None = None         # this manager's copy: {t, key, count}
        self.load_last: dict | None = None          # the router's counters at the last load sample (1.70)
        self.load_wake = asyncio.Event()            # its interval changed: sample now

    def snapshot(self) -> dict:
        return {"id": self.id, "name": self.row["name"], "host": self.row["host"], "port": self.row["port"],
                "online": self.online, "error": self.error, "checked": self.checked, "down_since": self.down_since,
                "status": self.status, "proxies": self.proxies, "names": self.names,
                "draft": self.draft, "alert": self.alert, "usage": self.usage, "exits": self.exits,
                "connection_check": self.connection_check, "scheduled": self.scheduled, "undone": self.undone,
                "sites": self.sites, "lists_copy": self.lists_copy}


def _safe_mode(rt: RouterRuntime) -> bool:
    """The router runs plain podkop: nothing is moved or held there."""
    return bool(((rt.status or {}).get("safe_mode") or {}).get("on"))


class Hub:
    def __init__(self, db: DB, key: Path, src: Path):
        self.db, self.key, self.src = db, key, src
        # the key the routers let forward connections (and nothing else), for probes run here
        self.forward_key = key.parent / "id_forward"
        self.engine = {"state": "", "error": ""}    # its download: "", "downloading", "failed"
        self.auto_engine = False     # serve: download podkop-engine at start when it isn't there
        self.selfwatch = None              # set by the command line: the manager's own watch (selfwatch.py)
        self.routers: dict[int, RouterRuntime] = {}
        self.subscribers: set[asyncio.Queue] = set()
        self.tasks: list[asyncio.Task] = []
        self.probes: dict[int, asyncio.Task] = {}
        self.jobs: set[asyncio.Task] = set()      # apply jobs being followed
        self.flush_lock = asyncio.Lock()           # one sender of the late notifications at a time
        self._probe_rows: dict = {}               # router id -> (run id, its rows' links and verdicts)

    # --- lifecycle ------------------------------------------------------------------
    async def start(self) -> None:
        if self.tasks:
            return
        for row in self.db.routers():
            self._start_router(row)
        self.tasks.append(asyncio.create_task(self._scheduler()))
        self.tasks.append(asyncio.create_task(self._pruner()))
        self.tasks.append(asyncio.create_task(self._backup_loop()))
        if self.selfwatch:
            self._was_down(self.selfwatch.down_for())
            self.tasks.append(asyncio.create_task(self.selfwatch.run()))
        self._resume()
        if self.auto_engine and not shutil.which("sing-box", path=self.probe_path):
            self.download_engine()

    def _was_down(self, gap: float | None) -> None:
        """After a start: the manager was not running for a while, and what
        the routers reported in that time was not sent to anybody."""
        settings = self.db.get_setting("notify", notify.DEFAULTS)
        if gap is None or not notify.configured(settings):
            return
        since = dt.datetime.fromtimestamp(time.time() - gap).strftime("%d.%m %H:%M")
        message = (f"podkop-manager runs again. It was not running for {notify.span(gap)} (since {since}); "
                   "alerts from the routers in that time were not sent.")
        self._background_task(self.send_notification(settings, message, {"event": "manager_started", "data": {"down_seconds": int(gap)}}))

    async def stop(self) -> None:
        for rt in list(self.routers.values()):
            await self._stop_router(rt.id)
        for t in [*self.tasks, *self.probes.values(), *self.jobs]:
            t.cancel()
        self.tasks, self.probes, self.jobs = [], {}, set()

    def _start_router(self, row: dict) -> RouterRuntime:
        rt = RouterRuntime(row, self.key)
        self.routers[rt.id] = rt
        ev = self.db.one(f"SELECT id, type, t FROM events WHERE router_id = ? AND type IN "
                         f"({', '.join('?' * len(ALERT_EVENTS))}) ORDER BY id DESC LIMIT 1", rt.id, *ALERT_EVENTS)
        if ev and not any(ends_alert(ev["type"], e["type"], json.loads(e["data"])) for e in self.db.q(
                "SELECT type, data FROM events WHERE router_id = ? AND id > ? AND type IN (?, 'vpn')",
                rt.id, ev["id"], ALERT_ENDS.get(ev["type"]))):
            rt.alert = {"type": ev["type"], "t": ev["t"]}
        rt.scheduled = self.db.scheduled(rt.id)
        rt.undone = self.db.get_setting(f"last_undone:{rt.id}")
        self.update_draft(rt)
        self.db.sync_sub_keys(rt.id, self.db.probe_settings(rt.id)["keys"])
        if bad := self.db.get_setting(f"bad_servers:{rt.id}"):       # marks of before 1.71 had sid and spx in their keys
            self.db.set_setting(f"bad_servers:{rt.id}", {       # (of two for one server the longer one)
                podkop.server_key(k): v for k, v in sorted(bad.items(), key=lambda kv: kv[1].get("until", 0))})
        try:
            self._lists_to_rules(rt.id)
            self._countries_to_rules(rt.id)
        except ValueError as e:      # odd old probe options: leave the rules as they are
            log.warning("router %s: old probe settings not converted: %s", rt.id, e)
        rt.tasks = [asyncio.create_task(self._poll_loop(rt)), asyncio.create_task(self._watch_loop(rt)),
                    asyncio.create_task(self._usage_loop(rt)), asyncio.create_task(self._connection_loop(rt)),
                    asyncio.create_task(self._site_loop(rt)), asyncio.create_task(self._load_loop(rt))]
        return rt

    async def _stop_router(self, rid: int) -> None:
        rt = self.routers.pop(rid, None)
        probe = self.probes.pop(rid, None)
        if rt:
            for t in rt.tasks + [x for x in (rt.exit_task, probe) if x]:
                t.cancel()
            rt.agent.close()

    def add_router(self, row: dict) -> None:
        self._start_router(row)

    async def remove_router(self, rid: int) -> None:
        await self._stop_router(rid)
        self.db.delete_router(rid)

    def get(self, rid: int) -> RouterRuntime:
        rt = self.routers.get(rid)
        if rt is None:
            raise KeyError(rid)
        return rt

    # --- live updates -----------------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        if not self.subscribers:            # the first viewer: what is shown is fresh at once
            for rt in self.routers.values():
                if time.time() - rt.checked >= POLL_SECONDS:
                    rt.wake.set()
        self.subscribers.add(q)
        return q

    def poll_seconds(self) -> int:
        """Every status call starts a dozen programs on the router: often only
        while a page shows it."""
        return POLL_SECONDS if self.subscribers else POLL_IDLE_SECONDS

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def publish(self, msg: dict) -> None:
        for q in list(self.subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    # --- polling and the event stream ------------------------------------------------
    async def refresh(self, rt: RouterRuntime) -> None:
        try:
            old = (rt.status or {}).get("agent")
            rt.status = await rt.agent.call("status", timeout=30)
            if isinstance(rt.status.get("time"), (int, float)):      # agent 0.26: the router's clock against this server's
                rt.status["clock_off"] = round(time.time() - rt.status["time"])
            self._clear_heal_alert(rt)
            self._check_daemon(rt)
            self._check_fds(rt)
            if rt.status.get("agent") != old:
                rt.exit_ip = True                 # a new agent may have exit-ip
                if (rt.connection_check.get("code") == "agent_upgrade"
                        and connection_support(rt.status.get("agent"))["supported"] is True):
                    rt.connection_check = {}
            if rt.status.get("fingerprint") != rt.names_fp:
                self._got_config(rt, await rt.agent.call("config-get", timeout=30))
            rt.proxies = rt.status.pop("proxies", None)      # agent 0.10: in the same answer
            if rt.proxies is None and rt.status["podkop"]["running"]:
                with contextlib.suppress(AgentError):
                    rt.proxies = await rt.agent.call("proxies", timeout=30)
            rt.online, rt.error, rt.down_since = True, "", None
            if rt.offline_told:
                rt.offline_told = False
                self._event(rt, "router_online", {})
            self._check_exits(rt)
            if not rt.lists_busy and (rt.status.get("lists") or {}).get("state"):
                rt.lists_busy = True
                self._background(rt, self.sync_lists(rt))
        except AgentError as e:
            rt.online, rt.error = False, e.message
            rt.down_since = rt.down_since or time.time()
            if not rt.offline_told and time.time() - rt.down_since >= OFFLINE_SECONDS:
                rt.offline_told = True
                self._event(rt, "router_offline", {"message": e.message})
        except (KeyError, TypeError, AttributeError) as e:     # an answer without the expected fields
            log.warning("status of %s: unexpected answer: %r", rt.row["host"], e)
            rt.online, rt.error = False, "podkop-agent gave an unexpected answer"
            rt.down_since = rt.down_since or time.time()
        rt.checked = time.time()
        self.publish({"type": "router", "router": rt.snapshot()})

    def agent_tried(self, rid: int) -> dict:
        """Before a router gets this manager's agent: has another router run
        that version, and for how long without trouble? -> {version, routers:
        [{name, hours, trouble}]} (a new agent is best tried on a spare router
        first: a bad one stops podkop for everyone behind this one)."""
        m = re.search(r'^AGENT_VERSION="([^"]+)"', (self.src / "router" / "podkop-agent").read_text(), re.M)
        version = m.group(1) if m else ""
        out = []
        for other in self.routers.values():
            if other.id == rid or ((other.status or {}).get("agent") or {}).get("version") != version:
                continue
            since, trouble = None, False
            for e in self.db.events(other.id, 500):          # newest first
                if e["type"] == "agent_started" and (e["data"] or {}).get("version") == version:
                    since = e["t"]
                    break
                if e["type"] in ("agent_stuck", "recovery_failed", "recovery_gave_up", "safe_mode", "sentinel_restart"):
                    trouble = True
            out.append({"name": other.row["name"], "hours": round((time.time() - since) / 3600, 1) if since else None,
                        "trouble": trouble})
        return {"version": version, "routers": out}

    def _check_daemon(self, rt: RouterRuntime) -> None:
        """The agent's daemon is the router's watchdog, self-heal and kill
        switch; when it stands still nothing on the router says so."""
        d = rt.status.get("daemon")
        if not isinstance(d, dict):          # an agent before 0.22.1
            return
        beat = d.get("beat")
        stuck = (beat is None or beat > STUCK_SECONDS) and (rt.status.get("uptime") or 0) > STUCK_SECONDS
        if stuck and not rt.stuck_told:
            rt.stuck_told = True
            self._event(rt, "agent_stuck", {"seconds": beat})
        elif not stuck:
            if (rt.alert or {}).get("type") == "agent_stuck":     # (also one from before this manager's start)
                rt.alert = None
            if rt.stuck_told:
                rt.stuck_told = False
                self._event(rt, "agent_ok", {})

    def _check_fds(self, rt: RouterRuntime) -> None:
        """sing-box that runs out of file descriptors stops answering DNS for
        the whole network (podkop issue 460: a loop on its own DNS inbound,
        35 minutes); the count climbs for a while first, which is the moment
        to say so (agent 0.28)."""
        fds = ((rt.status or {}).get("singbox") or {}).get("fds")
        if not isinstance(fds, dict) or not fds.get("limit"):
            return
        share = fds["open"] / fds["limit"]
        if share >= FDS_HIGH and not rt.fds_told:
            rt.fds_told = True
            self._event(rt, "fds_high", {"open": fds["open"], "limit": fds["limit"]})
        elif share < FDS_OK:
            if (rt.alert or {}).get("type") == "fds_high":
                rt.alert = None
            if rt.fds_told:
                rt.fds_told = False
                self._event(rt, "fds_ok", {"open": fds["open"], "limit": fds["limit"]})

    def _clear_heal_alert(self, rt: RouterRuntime) -> None:
        """A "group down" alert goes once the router has no group down (its
        recovery event may have been missed, e.g. while the manager was away)."""
        heal = (rt.status or {}).get("heal")
        if ((rt.alert or {}).get("type") == "group_down" and isinstance(heal, dict)
                and time.time() - rt.alert["t"] > 60
                and not any(g.get("reported") or g.get("alerted") for g in (heal.get("groups") or {}).values())):
            rt.alert = None

    # --- where each section's traffic leaves to the internet ------------------------
    def _check_exits(self, rt: RouterRuntime) -> None:
        """Look up the exit IP of the sections whose server changed, or whose
        last lookup is old, in the background."""
        if not rt.exit_ip or not rt.config or (rt.exit_task and not rt.exit_task.done()):
            return
        targets = podkop.exit_targets(rt.config["config"], rt.proxies)
        for s in [s for s in rt.exits if s not in targets]:
            del rt.exits[s]
        now = time.time()
        todo = {s: t for s, t in targets.items()
                if (e := rt.exits.get(s)) is None or e.get("server") != t
                or now - e["t"] > (EXIT_RETRY_SECONDS if e.get("error") else EXIT_SECONDS)}
        if todo:
            rt.exit_task = asyncio.create_task(self._read_exits(rt, todo))

    async def _read_exits(self, rt: RouterRuntime, todo: dict) -> None:
        if rt.exit_batch:               # agent 0.10: every section in one call, looked up side by side
            try:
                got = await rt.agent.call("exit-ips", payload={"sections": list(todo)}, timeout=120)
                for section, target in todo.items():
                    e = got.get(section) if isinstance(got, dict) else None
                    if isinstance(e, dict) and e.get("ip"):
                        rt.exits[section] = {**e, "t": time.time()}
                    else:
                        rt.exits[section] = {"server": target, "t": time.time(),
                                             "error": (e or {}).get("error") or "no answer"}
                self.publish({"type": "router", "router": rt.snapshot()})
                return
            except AgentError as e:
                if not (e.code == "bad_request" and e.message.startswith("unknown command")):
                    for section, target in todo.items():
                        rt.exits[section] = {"server": target, "error": e.message, "t": time.time()}
                    self.publish({"type": "router", "router": rt.snapshot()})
                    return
                rt.exit_batch = False       # an agent before 0.10: one section at a time
        for section, target in todo.items():
            try:
                e = await rt.agent.call("exit-ip", section, timeout=30)
                rt.exits[section] = {**e, "t": time.time()}
            except AgentError as e:
                if e.code == "bad_request" and e.message.startswith("unknown command"):
                    rt.exit_ip = False          # an agent before 0.3.2
                    return
                rt.exits[section] = {"server": target, "error": e.message, "t": time.time()}
            self.publish({"type": "router", "router": rt.snapshot()})

    async def _poll_loop(self, rt: RouterRuntime) -> None:
        last = 0.0
        while True:
            # a burst of events (a reload: groups down and up, servers…) is one status call, not
            # one each: "status" starts a few dozen programs on the router
            gap = WAKE_GAP - (time.monotonic() - last)
            if gap > 0:
                await asyncio.sleep(gap)
            last = time.monotonic()
            rt.wake.clear()         # before: a wake during the refresh starts the next one at once
            try:
                await self.refresh(rt)
            except Exception:  # noqa: BLE001 - polling must go on whatever happens
                log.exception("poll %s", rt.row["host"])
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(rt.wake.wait(), timeout=self.poll_seconds())

    async def _watch_loop(self, rt: RouterRuntime) -> None:
        delay = 5
        while True:
            try:
                since = self.db.router(rt.id)["last_event"] or ""
                async for m in rt.agent.watch(since):
                    delay = 5
                    try:
                        self._on_message(rt, m)
                    except Exception:  # noqa: BLE001 - skipped, or the agent would replay it for ever
                        log.exception("message of %s: %r", rt.row["host"], m)
                        if isinstance(m, dict) and m.get("id"):
                            self.db.update_router(rt.id, last_event=m["id"])
            except AgentError as e:
                log.info("watch %s: %s", rt.row["host"], e.message)
            except Exception:  # noqa: BLE001 - keep the stream alive whatever happens
                log.exception("watch %s", rt.row["host"])
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def _on_message(self, rt: RouterRuntime, m: dict) -> None:
        typ = m.get("type")
        if typ == "hello":
            if rt.fill_task:
                rt.fill_task.cancel()
            rt.fill_task = self._background(rt, self.fill_logs(rt))
            return
        if typ == "log":
            line = str(m.get("line", ""))
            # (still on its way when the router's buffer was read: stored from there)
            if stored := rt.filled[line] > 0:
                rt.filled[line] -= 1
            line = rt.request_logs.enrich(line)
            p = podkop.parse_log(line)
            if not stored:
                self.db.add_log(rt.id, line, p["source"], p["level"])
            # (an info line is no failure, whatever words it has: "TLS: Initial packet from …";
            # but OpenVPN says at info that the VPN server went silent)
            if (p["level"] in ("warn", "error") or "Inactivity timeout (--ping-" in line) and (observation := reliability.log_observation(line)):
                self.observe(rt, "router", observation)
                self._server_error(rt, observation)
                self._urltest_switch(rt, observation)
            if not stored:
                self.publish({"type": "log", "router_id": rt.id, "line": line, "t": time.time(), **p,
                              "short": podkop.short_log(p), "problem": reliability.problem_key(p)})
            return
        data = {k: v for k, v in m.items() if k not in ("id", "t", "type")}
        if typ == "server_switched":        # the servers' names, for the message and the events list
            data.update(from_name=rt.names.get(data.get("from"), data.get("from")), to_name=rt.names.get(data.get("to"), data.get("to")))
            if data.get("section"):
                self.db.add_switch(rt.id, str(data["section"]), str(data.get("from") or ""), str(data.get("to") or ""), "moved")
        self.db.add_event(rt.id, typ, dict(data, agent_time=m.get("t")))
        if typ in ALERT_EVENTS:
            rt.alert = {"type": typ, "t": time.time()}
        elif rt.alert and ends_alert(rt.alert["type"], typ, data):
            rt.alert = None
        if typ == "group_down":
            self._background(rt, self.heal(rt, data))
        elif typ == "apply_interrupted" and data.get("job"):
            # the router rebooted (or the agent was killed) during a change: its job is gone
            # with the RAM, this event says how it ended
            for v in self.db.q("SELECT id FROM versions WHERE router_id = ? AND job = ? AND state IN ('pending', 'running')",
                               rt.id, data["job"]):
                bad = "could not" in str(data.get("message") or "")
                self.db.update_version(v["id"], state="failed" if bad else "reverted", message=data.get("message") or "interrupted")
        if m.get("id"):
            self.db.update_router(rt.id, last_event=m["id"])
        self._notify(rt, typ, data)
        self.publish({"type": "event", "router_id": rt.id, "event": typ, "data": data, "t": m.get("t")})
        rt.wake.set()

    async def fill_logs(self, rt: RouterRuntime) -> None:
        """After the log stream (re)starts: the lines the router wrote while
        nobody listened, from its own log buffer. They are stored and shown,
        nothing else: no alert and no server move for something that is over."""
        for _ in range(FILL_TRIES):
            # logread -f runs by then: no gap between the buffer and the stream
            await asyncio.sleep(max(FILL_DELAY, rt.fill_next - time.monotonic()))
            rt.fill_next = time.monotonic() + FILL_GAP
            started = time.time()
            rt.wake.set()
            while not rt.online or rt.checked < started:      # its clock, time zone and boot time, as they are now
                await asyncio.sleep(1)
            try:
                lines = await rt.agent.call("logs", "5000")
            except AgentError as e:
                log.info("log buffer of %s: %s", rt.row["host"], e.message)
                continue
            if not isinstance(lines, list):         # (null: the router could not put it together)
                log.info("log buffer of %s: no answer", rt.row["host"])
                continue
            if self.routers.get(rt.id) is rt and (count := self.store_missed(rt, lines)):
                self.publish({"type": "logs_filled", "router_id": rt.id, "count": count})
            return

    def store_missed(self, rt: RouterRuntime, lines: list[str]) -> int:
        """Stores the lines of the router's buffer that are not stored yet, with the time the router wrote them."""
        now, status = time.time(), rt.status or {}
        zone = (status.get("router") or {}).get("utc_offset") or ""
        off = status.get("clock_off") or 0
        off = off if abs(off) > CLOCK_OFF else 0
        # the buffer starts at the router's boot; until its clock is set its lines have an older time
        boot = rt.checked - status["uptime"] if status.get("uptime") else 0
        context, rows, times = podkop.RequestLogContext(), [], []
        for raw in lines:
            line = context.enrich(raw)
            if (t := podkop.log_time(raw, zone)) is not None:
                rows.append((min(max(t + off, boot), now), raw, line))
                times.append(t + off)
        if not rows:
            return 0
        # stored lines to compare with: of this boot (the clock may start at the same time at each boot; 600 s:
        # its time is not exact), and all of it if the clock was set back: those were stored at the right time
        since = boot - 600
        if not any(a - b > 86400 for a, b in zip(times, [*times[1:], now])):
            since = max(since, min(r[0] for r in rows) - 86400)
        # the same text twice in one second is two lines: counted, not only looked up
        have = collections.Counter(podkop.raw_line(r["line"]) for r in self.db.q(
            "SELECT line FROM logs WHERE router_id = ? AND t >= ?", rt.id, since))
        oldest, missed = now - self.db.get_setting("log_days", 14) * 86400, []
        rt.filled = collections.Counter()
        for t, raw, line in rows:
            if have[key := podkop.raw_line(raw)] > 0:
                have[key] -= 1
            elif t >= oldest:               # (older ones are pruned)
                p = podkop.parse_log(line)
                missed.append((t, line, p["source"], p["level"]))
                rt.filled[raw] += 1
        self.db.add_logs(rt.id, missed)
        return len(missed)

    # --- config ------------------------------------------------------------------------
    def observe(self, rt: RouterRuntime, source: str, observation: dict) -> None:
        cfg = (rt.config or {}).get("config", {})
        if observation["kind"] == "switch":
            for group in (rt.proxies or {}).get("groups", []):
                if group["name"] == observation["scope"]:
                    group["now"] = observation["server"]
        # built only for a new incident: a burst of failing lines is one incident
        self.db.observe(rt.id, source, observation, lambda: {
            "selected": reliability.selections(cfg, rt.proxies),
            "server_names": podkop.tag_names(cfg),
            "server_ids": {t: reliability.identity(v[1]) for t, v in podkop.tag_links(cfg).items()},
            "fingerprint": (rt.config or {}).get("fingerprint"),
            "last_check": rt.connection_check,
        })
        self.publish({"type": "reliability", "router_id": rt.id})

    async def _connection_loop(self, rt: RouterRuntime) -> None:
        interval = reliability.DEFAULTS["interval"]
        while True:
            try:
                opts = self.db.get_setting(f"reliability:{rt.id}", reliability.DEFAULTS)
                interval = opts["interval"]
                if opts["enabled"] and rt.online:
                    # a check runs a sing-box of its own on the router (seconds of
                    # its CPU): while nothing is wrong, less often
                    if reliability.calm(await self.check_connections(rt.id)):
                        interval = min(interval * CALM_CHECKS, max(interval, 300))
            except AgentError as e:
                if e.code != "busy":        # a probe or an apply runs: the last result stays
                    rt.connection_check = {"checked": time.time(), "error": e.message, "code": e.code}
                    self.publish({"type": "reliability", "router_id": rt.id})
            except Exception:
                log.exception("connection checks for router %s", rt.id)
            await asyncio.sleep(interval)

    async def _site_loop(self, rt: RouterRuntime) -> None:
        """Every N seconds (Connection health → Protection and settings) the
        router opens a few sites of each proxy and VPN rule; its rules are
        green on the pages only while they answer."""
        while True:
            opts = self.db.get_setting(f"site_checks:{rt.id}", sites.DEFAULTS)
            try:
                if not opts["enabled"]:
                    rt.sites = {"off": True}
                elif rt.online and rt.status:
                    await self.check_sites(rt, opts)
                if rt.online and rt.status:
                    await self.keep_holds(rt)
            except AgentError as e:
                if e.code != "busy":        # an apply: the last result stays until the next round
                    rt.sites = {**rt.sites, "error": e.message, "error_t": time.time()}
                    self.publish({"type": "router", "router": rt.snapshot()})
            except Exception:
                log.exception("site checks for router %s", rt.id)
            rt.site_wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                # (no result yet, e.g. the router's status not read: soon again)
                await asyncio.wait_for(rt.site_wake.wait(), opts["interval"] if rt.sites.get("t") else min(15, opts["interval"]))

    async def _load_loop(self, rt: RouterRuntime) -> None:
        """The router's CPU, memory and traffic, a sample every N seconds (Router load)."""
        while True:
            interval = self.db.get_setting(f"load:{rt.id}", routerload.DEFAULTS)["interval"]
            try:
                if interval and rt.online and "load" in (((rt.status or {}).get("agent") or {}).get("capabilities") or []):
                    await self.read_load(rt, interval)
            except AgentError as e:
                log.info("load %s: %s", rt.row["host"], e.message)
            except Exception:  # noqa: BLE001 - keep sampling whatever happens
                log.exception("load %s", rt.row["host"])
            rt.load_wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                # (no counters yet, e.g. the router's status not read: soon again)
                await asyncio.wait_for(rt.load_wake.wait(), (interval or 3600) if rt.load_last or not interval else min(15, interval))

    async def read_load(self, rt: RouterRuntime, interval: int) -> None:
        cur = await rt.agent.call("load", timeout=20)
        row, rt.load_last = routerload.sample(rt.load_last, cur, interval), cur
        if row:
            self.db.add_load(rt.id, time.time(), row)
            self.publish({"type": "load", "router_id": rt.id})

    async def check_sites(self, rt: RouterRuntime, opts: dict) -> None:
        if "site-check" not in ((rt.status.get("agent") or {}).get("capabilities") or []):
            rt.sites = {"unsupported": True}
            return
        cfg = self.cached_config(rt) or await self.config(rt.id)
        chosen = sites.picks(cfg["config"], opts.get("domains") or {}, rt.site_skip)
        domains = list(dict.fromkeys(d for p in chosen.values() for d in p["domains"]))
        answers = {}
        for i in range(0, len(domains), sites.MAX_DOMAINS):      # (the agent takes 64 at a time)
            answers.update(await rt.agent.call("site-check", payload={"domains": domains[i:i + sites.MAX_DOMAINS]}, timeout=180))
        rules = {rule: dict(sites.verdict(p["domains"], answers), auto=p["auto"]) for rule, p in chosen.items()}
        # a site that fails while other rules on the same server open theirs: the site's fault
        vpn = {x["name"] for x in cfg["config"].get("sections", []) if (x.get("options") or {}).get("connection_type") == "vpn"}
        servers = reliability.selections(cfg["config"], rt.proxies)
        rules = sites.blame(rules, servers, vpn)
        for rule, v in rules.items():
            for d, x in v["sites"].items():
                alone = v["auto"] and not x["ok"] and x.get("site")
                rt.site_alone[(rule, d)] = rt.site_alone.get((rule, d), 0) + 1 if alone else 0
                if rt.site_alone[(rule, d)] >= sites.SKIP_AFTER:
                    rt.site_skip.setdefault(rule, set()).add(d)
        rt.sites = {"t": time.time(), "interval": opts["interval"], "rules": rules}
        self.publish({"type": "router", "router": rt.snapshot()})
        # none of a rule's sites opened through podkop, twice in a row, while another rule's
        # did (or it is the only rule checked): another of its servers. (A DNS answer that
        # goes around podkop is not a server's fault.) A segment's failure counts for the
        # rule whose server it uses (after blame() no other rule on that server works).
        held = set(self.hold_list(rt.id))      # a held rule moves only this way: whatever auto_switch says
        links, owners = podkop.tag_links(cfg["config"]), {}
        for rule in rules:
            own = links.get(servers.get(rule), (rule,))[0]
            # (the owner may be on another server now: moved, or the segment uses one server of it)
            owners[rule] = own if servers.get(own) == servers.get(rule) else rule
        failed = {}                            # rule -> the site to test its servers with: its own first
        for rule, v in rules.items():
            if (v["state"] == "bad" and all(x.get("server") for x in v["sites"].values())
                    and (owners[rule] == rule or owners[rule] not in failed)):
                failed[owners[rule]] = next(iter(v["sites"]))
        rt.site_fails = {rule: rt.site_fails.get(rule, 0) + 1 for rule in failed}
        for rule, site in failed.items():
            others = [x["state"] for r, x in rules.items() if owners[r] != rule and x["state"] != "none"]
            if (rt.site_fails[rule] >= sites.SWITCH_AFTER and (opts.get("auto_switch", True) or rule in held)
                    and (not others or "ok" in others)):
                # a segment's site, not its own: when no server opens it, only that site waits
                other = site not in rules.get(rule, {}).get("sites", {})
                if not other or time.time() >= rt.none_sites.get((rule, site), 0):
                    self._background(rt, self.switch_server(rt, rule, site, "its sites did not open", other))
        self.restart_check(rt, opts)

    def restart_check(self, rt: RouterRuntime, opts: dict, now: float | None = None) -> None:
        """podkop restarted (1.69) when the sites of a rule have not opened for
        restart_after seconds while another rule's do: moving the rule to its
        other servers did not help, so sing-box or podkop's nft sets are
        stuck (podkop's start fills them again). Only for a rule seen working
        since this manager started; not for a pinned or VPN rule (its tunnel)
        or one self-heal has down (no server answers, or its kill switch
        refuses): a restart does not bring those back. At most once in
        RESTART_PAUSE (kept in the database: a redeploy does not reset it),
        and a rule a restart did not bring back does not ask again until its
        sites open."""
        now = time.time() if now is None else now
        rules = (rt.sites or {}).get("rules") or {}
        for rule in list(rt.site_bad_since):
            if rule not in rules:
                rt.site_bad_since.pop(rule)
        for rule, v in rules.items():
            if v["state"] == "bad" and all(x.get("server") for x in v["sites"].values()):
                rt.site_bad_since.setdefault(rule, now)
            else:
                rt.site_bad_since.pop(rule, None)
                if v["state"] == "ok":
                    rt.restart_spent.discard(rule)
                    rt.site_ok_seen.add(rule)
        if not opts.get("auto_restart", True):
            return
        after = opts.get("restart_after", sites.DEFAULTS["restart_after"])
        cfg = (rt.config or {}).get("config") or {}
        vpn = {x["name"] for x in cfg.get("sections", []) if (x.get("options") or {}).get("connection_type") == "vpn"}
        down = set((((rt.status or {}).get("heal") or {}).get("groups") or {}))
        due = sorted(r for r, t in rt.site_bad_since.items()
                     if now - t >= after and r in rt.site_ok_seen and r not in rt.restart_spent
                     and r not in self.pinned(rt) and r not in vpn and r not in down)
        working = [r for r, v in rules.items() if v["state"] == "ok" and r not in rt.site_bad_since]
        podkop_st = (rt.status or {}).get("podkop") or {}
        last = self.db.get_setting(f"auto_restart_at:{rt.id}", 0) or 0
        if (not due or not working or now - last < sites.RESTART_PAUSE
                or podkop_st.get("busy") or not podkop_st.get("running")):
            return
        self.db.set_setting(f"auto_restart_at:{rt.id}", now)
        rt.restart_spent |= set(due)
        self._background(rt, self.restart_for_sites(rt, due, round((now - min(rt.site_bad_since[r] for r in due)) / 60)))

    async def restart_for_sites(self, rt: RouterRuntime, rules: list, minutes: int) -> None:
        try:
            await rt.agent.call("service", "restart", timeout=90)
        except AgentError as e:
            if e.code == "busy":        # an apply runs: podkop was not restarted, so this was not the rules' one try
                log.info("router %s: podkop not restarted for %s: %s", rt.id, ", ".join(rules), e.message)
                rt.restart_spent -= set(rules)
                self.db.set_setting(f"auto_restart_at:{rt.id}", time.time() - sites.RESTART_PAUSE + sites.RESTART_RETRY)
                return
            self._event(rt, "podkop_restart_failed", {"rules": rules, "message": e.message})
            return
        self._event(rt, "podkop_restart_sites", {"rules": rules, "minutes": minutes})

    async def sync_lists(self, rt: RouterRuntime) -> None:
        """podkop's IP lists (1.69): the router keeps a copy of its subnet sets
        (RAM) after each update that worked; the manager keeps the newest one
        too and sends it back when podkop's update failed and the router has
        none for its settings now (after a reboot: RAM is empty)."""
        try:
            st = rt.status.get("lists") or {}
            if "lists" not in ((rt.status.get("agent") or {}).get("capabilities") or []):
                return
            mine = self.db.get_setting(f"lists_copy:{rt.id}", None) or {}
            theirs = st.get("copy") or {}
            if theirs.get("from") == "router" and theirs.get("t", 0) > mine.get("t", 0):
                got = await rt.agent.call("lists-get", timeout=30)
                if isinstance(got, dict) and isinstance(got.get("sets"), dict) and got.get("key") and got.get("t"):
                    self.db.set_setting(f"lists_copy:{rt.id}", got)
                    mine = got
            elif (st.get("state") in ("failed", "partial", "hung") and mine.get("key") == st.get("key")
                    and (theirs.get("key") != st.get("key") or theirs.get("t", 0) < mine.get("t", 0))
                    and time.time() - rt.lists_sent >= LISTS_RESEND):
                rt.lists_sent = time.time()
                await rt.agent.call("lists-put", payload=mine, timeout=60)
        except AgentError as e:
            log.info("IP lists of %s: %s", rt.row["host"], e.message)
        finally:
            rt.lists_busy = False
        if mine.get("t"):
            rt.lists_copy = {"t": mine["t"], "key": mine.get("key"),
                             "count": sum(len(v) for v in (mine.get("sets") or {}).values() if isinstance(v, list))}

    def _server_error(self, rt: RouterRuntime, obs: dict) -> None:
        """A server of a rule fails in sing-box's log (a timeout, a reset, a
        closed connection: SERVER_ERRORS): ERRORS of them in ERRORS_SECONDS,
        to 2 destinations at least (a bad server fails everything; one dead
        site is not its fault), is a burst. A burst counts towards the
        server's bad mark (bad_burst); when it is the server a URLTest rule
        uses now, the rule moves to another of its servers."""
        msg = obs.get("message", "").lower()
        tag = obs.get("scope", "")
        if obs.get("kind") != "transport" or not podkop.SERVER_TAG.fullmatch(tag) \
                or not any(x in msg for x in sites.SERVER_ERRORS):
            return
        now, dest = time.time(), obs.get("destination", "")
        # "listen packet connection": the server could not carry UDP (QUIC) at all
        if not dest and "listen packet" in msg:
            dest = sites.UDP
        seen = [x for x in rt.server_errors.get(tag, []) if now - x[0] < sites.ERRORS_SECONDS] + [(now, dest)]
        rt.server_errors[tag] = seen
        hosts = {d.rsplit(":", 1)[0] for _, d in seen}
        # a bad server fails every destination; UDP failing alone is the server too (TCP checks pass then)
        if len(seen) < sites.ERRORS or (len(hosts) < 2 and hosts != {sites.UDP}):
            return
        rt.server_errors.pop(tag, None)
        rt.recent_bad[tag] = now
        self._degraded(rt, tag, now)
        # several servers fail at once: the provider's line or the router, not the servers
        # (nor those whose burst came first); a server that several rules list is one
        cfg = (rt.config or {}).get("config") or {}
        links = podkop.tag_links(cfg)
        failing = ({t for t, v in rt.server_errors.items() if v and now - v[-1][0] < sites.ERRORS_SECONDS}
                   | {t for t, last in rt.recent_bad.items() if now - last < sites.ERRORS_SECONDS})
        if len({podkop.server_key(links[t][1]) if t in links else t for t in failing}) < sites.LINE_TAGS:
            self.bad_burst(rt, tag, now)
        else:
            self._undo_bursts(rt, failing, now)
        # the rule the server belongs to: segments that send through it have the same selection
        rule = podkop.tag_rule(tag)
        if (reliability.selections(cfg, rt.proxies).get(rule) != tag
                or not (self.db.get_setting(f"site_checks:{rt.id}", sites.DEFAULTS).get("auto_switch", True)
                        or rule in self.hold_list(rt.id))):
            return
        # the rule's own site, else the website that failed last (a name, not an address; not a mail or push port)
        names = [h for h, _, port in (d.rpartition(":") for _, d in reversed(seen)) if port == "443" and sites.NAME.fullmatch(h.lower())]
        own = list((((rt.sites or {}).get("rules") or {}).get(rule) or {}).get("sites") or {})
        site = (own or names or [sites.HOLD_SITE])[0]
        self._background(rt, self.switch_server(rt, rule, site, f"{tag} failed {len(seen)} times in {sites.ERRORS_SECONDS // 60} min"))

    def _degraded(self, rt: RouterRuntime, tag: str, now: float) -> None:
        """A rule whose servers keep failing in bursts (an evening when the
        servers are busy): one event for DEGRADED_SPAN of trouble, not one per switch."""
        rule = podkop.tag_links((rt.config or {}).get("config") or {}).get(tag, ("", ""))[0]
        if not rule:
            return
        seen = [x for x in rt.rule_bursts.get(rule, []) if now - x[0] < sites.DEGRADED_WINDOW] + [(now, tag)]
        rt.rule_bursts[rule] = seen
        if (len(seen) >= sites.DEGRADED_BURSTS and now - seen[0][0] >= sites.DEGRADED_SPAN
                and now - rt.degraded_at.get(rule, 0) >= sites.DEGRADED_QUIET):
            rt.degraded_at[rule] = now
            names = podkop.tag_names((rt.config or {}).get("config") or {})
            self._event(rt, "group_degraded", {"section": rule, "bursts": len(seen), "minutes": round((now - seen[0][0]) / 60),
                                               "servers": sorted({names.get(t, t) for _, t in seen})})

    # --- bad servers (1.67): kept out of the nightly pick and of moves for a while -------------
    def bad_burst(self, rt: RouterRuntime, tag: str, now: float | None = None) -> None:
        """A burst of errors of one server (at most one counted in ERRORS_SECONDS);
        BAD_BURSTS of them in BAD_WINDOW mark it bad for BAD_DAYS."""
        now = time.time() if now is None else now
        rule, link = podkop.tag_links((rt.config or {}).get("config") or {}).get(tag, ("", ""))
        key = podkop.server_key(link)       # (other rules may list it too: one server, one burst)
        if not link or now - rt.burst_at.get(key, 0) < sites.ERRORS_SECONDS:
            return
        rt.burst_at[key] = now
        bad = self.db.get_setting(f"bad_servers:{rt.id}", {}) or {}
        b = bad.get(key) or {}
        b.update(name=podkop.link_name(link), host=podkop.link_host(link), rule=rule,
                 bursts=[t for t in b.get("bursts", []) if now - t < sites.BAD_WINDOW] + [now])
        if len(b["bursts"]) >= sites.BAD_BURSTS and b.get("until", 0) <= now:
            b.update(since=now, until=now + sites.BAD_DAYS * 86400)
            self._event(rt, "server_bad", {"server": b["name"], "rule": rule, "tag": tag, "until": b["until"]})
        bad[key] = b
        self.db.set_setting(f"bad_servers:{rt.id}", bad)

    def _undo_bursts(self, rt: RouterRuntime, tags: set, now: float) -> None:
        """The line failed, not these servers: their bursts of the last
        ERRORS_SECONDS are taken back, and a bad mark that came of them."""
        links = podkop.tag_links((rt.config or {}).get("config") or {})
        bad = self.db.get_setting(f"bad_servers:{rt.id}", {}) or {}
        hit = [b for t in tags if t in links and (b := bad.get(podkop.server_key(links[t][1])))
               and any(now - x < sites.ERRORS_SECONDS for x in b["bursts"])]
        for b in hit:
            b["bursts"] = [x for x in b["bursts"] if now - x >= sites.ERRORS_SECONDS]
            if now - b.get("since", 0) < sites.ERRORS_SECONDS:
                del b["since"], b["until"]
        if hit:
            self.db.set_setting(f"bad_servers:{rt.id}", bad)

    def bad_servers(self, rid: int, now: float | None = None) -> dict:
        """server_key -> its record, for the servers kept out now."""
        now = time.time() if now is None else now
        return {k: v for k, v in (self.db.get_setting(f"bad_servers:{rid}", {}) or {}).items() if v.get("until", 0) > now}

    def forgive(self, rid: int, key: str) -> bool:
        bad = self.db.get_setting(f"bad_servers:{rid}", {}) or {}
        if key not in bad:
            return False
        del bad[key]
        self.db.set_setting(f"bad_servers:{rid}", bad or None)
        return True

    def _avoid_tags(self, rt: RouterRuntime, rule: str) -> list:
        """The rule's servers (sing-box tags) that are kept out now: bad ones,
        and those that failed in a burst within RECENT (no quick way back)."""
        bad, now = self.bad_servers(rt.id), time.time()
        return sorted(t for t, (r, link) in podkop.tag_links((rt.config or {}).get("config") or {}).items()
                      if r == rule and (podkop.server_key(link) in bad or now - rt.recent_bad.get(t, 0) < sites.RECENT))

    # --- switches (1.67): counted per rule -----------------------------------------------------
    @staticmethod
    def pinned(rt: RouterRuntime) -> set:
        return {p.get("section") for p in (rt.status or {}).get("pins") or [] if isinstance(p, dict)}

    def held(self, rt: RouterRuntime) -> set:
        """Rules whose selector is not on podkop's URLTest now: held, moved for a while, or pinned."""
        return {x.get("section") for x in (rt.status or {}).get("switched") or []} | self.pinned(rt)

    def _urltest_switch(self, rt: RouterRuntime, obs: dict) -> None:
        """podkop's URLTest moved to another server: counted when the rule's
        traffic follows it (not held, moved or pinned)."""
        if obs.get("kind") != "switch" or not obs.get("scope", "").endswith("-urltest-out"):
            return
        rule = obs["scope"][:-len("-urltest-out")]
        if rule not in self.held(rt):
            self.db.add_switch(rt.id, rule, obs.get("previous", ""), obs.get("server", ""), "urltest")

    # --- held rules (1.67): a rule stays on its server while its sites open ---------------------
    def hold_list(self, rid: int) -> list:
        return list(self.db.get_setting(f"hold:{rid}", []) or [])

    async def keep_holds(self, rt: RouterRuntime) -> None:
        """Each held rule that is not on a server of its own now (a reload, a
        restart of the router, just switched on) is held on the server its
        URLTest uses (unless that one is bad)."""
        held = self.hold_list(rt.id)
        st = rt.status or {}
        if not held or _safe_mode(rt) or "server-hold" not in ((st.get("agent") or {}).get("capabilities") or []):
            return
        cfg = (rt.config or {}).get("config") or {}
        urltest = {s["name"] for s in cfg.get("sections", []) if (s.get("options") or {}).get("proxy_config_type") == "urltest"}
        holding = {x.get("section") for x in st.get("switched") or [] if x.get("hold")}
        now, changed = time.time(), False
        for rule in held:
            if rule not in urltest or rule in holding or rule in self.pinned(rt) or now < rt.hold_after.get(rule, 0):
                continue
            rt.hold_after[rule] = now + sites.HOLD_RETRY
            own = list((((rt.sites or {}).get("rules") or {}).get(rule) or {}).get("sites") or {})
            try:
                r = await rt.agent.call("server-switch", rule, "hold", payload={
                    "url": f"https://{(own or [sites.HOLD_SITE])[0]}/", "avoid": self._avoid_tags(rt, rule)}, timeout=60)
                changed = changed or bool(r.get("held") or r.get("switched"))
            except AgentError as e:
                log.info("router %s: %s not held: %s", rt.id, rule, e.message)
        if changed:
            rt.wake.set()

    async def switch_server(self, rt: RouterRuntime, rule: str, site: str, why: str, other: bool = False) -> dict | None:
        """The router tests each server of the rule with the site and moves the
        rule to the fastest that opens it, for SWITCH_LEASE (agent server-switch).
        At most one try per rule in SWITCH_PAUSE; URLTest rules only. other: the
        site is a segment's; that it is dead must not stop the rule's own moves."""
        now = time.time()
        if now < rt.switch_after.get(rule, 0) or _safe_mode(rt):
            return None
        sec = next((x for x in ((rt.config or {}).get("config") or {}).get("sections", []) if x.get("name") == rule), None)
        opts = (sec or {}).get("options") or {}
        if opts.get("proxy_config_type") != "urltest":
            # (without the selections it is not known whose server failed)
            if opts.get("connection_type") == "proxy" and rt.proxies:
                self._not_moved(rt, rule, why, "it does not choose its server by URLTest")
            return None
        if "server-switch" not in (((rt.status or {}).get("agent") or {}).get("capabilities") or []):
            self._not_moved(rt, rule, why, "the router's podkop-agent is too old: update it")
            return None
        rt.switch_after[rule] = now + sites.SWITCH_PAUSE
        payload = {"url": f"https://{site}/", "lease": sites.SWITCH_LEASE}
        if "server-hold" in (((rt.status or {}).get("agent") or {}).get("capabilities") or []):
            # a held rule stays on the new server; neither goes to a bad one
            payload.update(avoid=self._avoid_tags(rt, rule), **({"lease": 0} if rule in self.hold_list(rt.id) else {}))
        try:
            r = await rt.agent.call("server-switch", rule, payload=payload, timeout=60)
        except AgentError as e:
            log.info("router %s: %s not switched (%s): %s", rt.id, rule, why, e.message)
            return None
        log.info("router %s: %s (%s): %s", rt.id, rule, why, r)
        if str(r.get("reason", "")).startswith("none"):     # the site itself, or every server: not soon again
            if other:
                rt.none_sites[(rule, site)] = time.time() + sites.NONE_PAUSE
            else:
                rt.switch_after[rule] = time.time() + sites.NONE_PAUSE
        if r.get("switched"):
            rt.site_fails[rule] = 0
            rt.wake.set()           # its new server on the pages at once
        return r

    def _not_moved(self, rt: RouterRuntime, rule: str, why: str, reason: str) -> None:
        """A failing rule the manager cannot move (the agent is not asked, so its
        log says nothing): one event per rule in DEGRADED_QUIET."""
        now = time.time()
        if now - rt.not_moved_at.get(rule, 0) >= sites.DEGRADED_QUIET:
            rt.not_moved_at[rule] = now
            self._event(rt, "server_not_moved", {"section": rule, "why": why, "reason": reason})

    async def check_connections(self, rid: int) -> dict:
        rt = self.get(rid)
        if rt.connection_lock.locked():
            raise AgentError("busy", "connection checks are already running")
        if rid in self.probes and not self.probes[rid].done():
            raise AgentError("busy", "connection checks wait while the full probe runs")
        async with rt.connection_lock:
            await require_connection_support(rt)
            # (the report's fingerprint is compared below, so a cached read cannot go unnoticed)
            cfg = self.cached_config(rt) or await self.config(rid)
            # An explicit stop, a draft or an in-progress apply must never
            # be counteracted by automatic eligibility changes.
            rt.proxies = await rt.agent.call("proxies", timeout=15)
            links = {tag: v[1] for tag, v in podkop.tag_links(cfg["config"]).items()}
            selected = list(dict.fromkeys(reliability.selections(cfg["config"], rt.proxies).values()))
            selected = [t for t in selected if t in links]
            history = self.db.get_setting(f"server_health:{rid}", {})
            # Reserve slots for backups and quarantined servers. Rotate
            # selected groups so a large config cannot starve later groups.
            if selected:
                n = rt.check_cursor % len(selected)
                selected = selected[n:] + selected[:n]
            tags = selected[:2]
            others = sorted((t for t in links if t not in tags),
                            key=lambda t: history.get(reliability.identity(links[t]), {}).get("checked", 0))
            tags += others[:4 - len(tags)]
            rt.check_cursor += 1
            payload = time.time() - rt.last_payload >= 300 or any(
                history.get(reliability.identity(links[t]), {}).get("download_status") == "down" for t in tags)
            try:
                report = await rt.agent.call("diagnostics", payload={"tags": tags, "payload": payload}, timeout=75)
            except AgentError as e:
                if ((e.code == "unsupported" and e.message == "reinstall agent for diagnostics")
                        or (e.code == "bad_request" and e.message == "unknown command diagnostics")):
                    # Also handle partial 0.8.0 installs with a missing helper.
                    rt.status["agent"]["capabilities"] = []
                    support = connection_support(rt.status["agent"])
                    raise AgentError("agent_upgrade", support["message"], support) from None
                raise
            if report.get("fingerprint") != cfg["fingerprint"]:
                raise AgentError("conflict", "configuration changed during checks")
            now = time.time()
            if payload:
                rt.last_payload = now
            opts = self.db.get_setting(f"reliability:{rid}", reliability.DEFAULTS)
            history = reliability.advance(history, report, links, opts, now)
            self.db.set_setting(f"server_health:{rid}", history)
            report["selected"] = reliability.selections(cfg["config"], rt.proxies)
            report["server_names"] = podkop.tag_names(cfg["config"])
            check_id = self.db.x("INSERT INTO connection_checks(router_id,t,report) VALUES (?,?,?)", rid, now, json.dumps(report))
            rt.connection_check = {"checked": now, "direct": reliability.checked_path(report.get("direct", [])),
                                   "router_dns": report.get("router_dns"), "primary_dns": report.get("primary_dns"),
                                   "provider_dns": report.get("provider_dns"),
                                   "wan": report.get("wan"), "load": report.get("load"),
                                   "available_kib": report.get("available_kib")}
            for tag, rows in report.get("nodes", {}).items():
                if reliability.checked_path(rows) == "down":
                    self.observe(rt, "active check", {"kind": "transport", "scope": tag,
                                                      "message": "Both test endpoints failed", "rows": rows})
            if opts["enabled"] and opts["auto_recover"] and not self.db.draft(rid):
                banned = reliability.eligibility(cfg["config"], links, history, report, now)
                report["eligibility"] = await rt.agent.call("eligibility", payload={
                    "fingerprint": cfg["fingerprint"], "banned": banned}, timeout=60)
                report["banned"] = report["eligibility"].get("banned", [])
                rt.connection_check["banned"] = report["banned"]
                self.db.x("UPDATE connection_checks SET report = ? WHERE id = ?", json.dumps(report), check_id)
            self.publish({"type": "reliability", "router_id": rid})
            return report

    def _got_config(self, rt: RouterRuntime, cfg: dict) -> None:
        rt.config = cfg
        rt.names, rt.names_fp = podkop.tag_names(cfg["config"]), cfg["fingerprint"]
        self.update_draft(rt)

    def cached_config(self, rt: RouterRuntime) -> dict | None:
        """The settings as last read, while the status poll (every 30 s) still
        shows the same fingerprint: for looking, not for an apply."""
        if (rt.online and rt.config and time.time() - rt.checked < 2 * POLL_SECONDS
                and (rt.status or {}).get("fingerprint") == rt.config.get("fingerprint")):
            return rt.config
        return None

    async def config(self, rid: int) -> dict:
        rt = self.get(rid)
        cfg = await rt.agent.call("config-get", timeout=30)
        self._got_config(rt, cfg)
        return cfg

    # --- the draft: changes made in the web interface, not applied yet ---------------
    def apply_in_flight(self, rid: int) -> bool:
        """A change is on its way to the router or running there now."""
        return bool(self.db.one("SELECT 1 AS x FROM versions WHERE router_id = ? AND state IN ('pending', 'running')", rid))

    def update_draft(self, rt: RouterRuntime) -> None:
        """Recount the draft's changes against the router's settings. While a
        change runs on the router nothing else happens: its settings move, and
        whether the draft is done is the job's to say (_track_job). Otherwise a
        draft the router has already is done (_draft_done), and one made on
        settings the router changed since (the nightly probe, self-heal, new
        servers of a key) is moved onto the router's settings now when no
        setting was changed on both sides (podkop.rebase)."""
        d = self.db.draft(rt.id)
        if not d or not rt.config:
            rt.draft = {"changes": None, "base": d["base"], "updated": d["updated"], "stale": None} if d else None
            return
        cur, fp = rt.config["config"], rt.config["fingerprint"]
        n = len(podkop.diff(cur, d["config"]))
        if self.apply_in_flight(rt.id):
            rt.draft = {"changes": n, "base": d["base"], "updated": d["updated"], "stale": False, "applying": True}
            return
        if n == 0:
            self._draft_done(rt)
            return
        conflicts: list = []
        if d["base"] != fp and d.get("base_config") is not None:
            config, conflicts = podkop.rebase(d["base_config"], d["config"], cur)
            if not conflicts:
                n = len(podkop.diff(cur, config))
                if n == 0:
                    self._draft_done(rt)
                    return
                self.db.set_draft(rt.id, config, fp, base_config=cur)
                d = self.db.draft(rt.id)
                log.info("router %s: draft moved onto the router's new settings", rt.id)
        rt.draft = {"changes": n, "base": d["base"], "updated": d["updated"], "stale": d["base"] != fp,
                    "conflicts": conflicts}

    def _draft_done(self, rt: RouterRuntime) -> None:
        """The router runs the draft now: it goes, with what was kept to undo it,
        and the switches of a loaded config are set (the router has
        its rules now). Not those of a scheduled change: they wait for it."""
        self.db.delete_draft(rt.id)
        for name in ("rules_base", "rule_keys_base", "rule_links_base"):
            self.db.set_setting(f"{name}:{rt.id}", None)
        rt.draft = None
        if self.db.get_setting(f"pending_version:{rt.id}") is None and self.has_pending(rt.id):
            self.after_apply_now(rt)

    def has_pending(self, rid: int) -> bool:
        return bool(self.db.get_setting(f"router_pending:{rid}"))

    def drop_pending(self, rid: int) -> None:
        for name in ("router_pending", "pending_version"):
            self.db.set_setting(f"{name}:{rid}", None)

    def _set_undone(self, rt: RouterRuntime, value: dict | None) -> None:
        rt.undone = value
        self.db.set_setting(f"last_undone:{rt.id}", value)

    async def diff(self, rid: int, config: dict) -> dict:
        cur = await self.config(rid)
        return {"fingerprint": cur["fingerprint"], "diff": podkop.diff(cur["config"], config)}

    async def validate(self, rid: int, config: dict) -> list:
        return (await self.get(rid).agent.call("validate", payload={"config": config}, timeout=90))["problems"]

    async def apply(self, rid: int, base: str, config: dict, note: str = "", trigger: str = "web") -> dict:
        rt = self.get(rid)
        cur = await self.config(rid)
        d = podkop.diff(cur["config"], config)
        vid = self.db.add_version(rid, config, d, note, base, trigger)
        return await self._send(rt, vid, base, config)

    async def _send(self, rt: RouterRuntime, vid: int, base: str, config: dict) -> dict:
        """The version to the router as an apply job, followed until it ends."""
        try:
            job = (await rt.agent.call("apply", payload={"base": base, "config": config}, timeout=30))["job"]
        except AgentError as e:
            # no answer in time: the router may have started the job all the same
            state = "unknown" if e.code == "timeout" else "failed"
            message = e.message + ("; the router may have applied it: look at its settings" if e.code == "timeout" else "")
            self.db.update_version(vid, state=state, message=message)
            v = self.db.version(vid) or {}
            if v.get("trigger") == "web" or v.get("due"):
                self._set_undone(rt, {"version": vid, "state": state, "t": time.time(), "message": message})
            self.update_draft(rt)
            raise
        self.db.update_version(vid, job=job, state="running")
        self._follow_job(rt, vid, job)
        return {"version": vid, "job": job}

    # --- changes scheduled for later ------------------------------------------------------
    def _scheduled_changed(self, rt: RouterRuntime) -> None:
        rt.scheduled = self.db.scheduled(rt.id)
        self.publish({"type": "router", "router": rt.snapshot()})

    async def schedule(self, rid: int, base: str, config: dict, note: str, due: float, trigger: str = "web") -> int:
        """Keeps the change and the router's settings it was made on, to apply
        at due; the draft it came from goes (the change is in History now)."""
        rt = self.get(rid)
        cur = await self.config(rid)
        if base != cur["fingerprint"]:
            raise AgentError("config_changed", "podkop's settings changed on the router after this draft was started")
        d = podkop.diff(cur["config"], config)
        if not d:
            raise AgentError("unchanged", "nothing to apply: the router already has these settings")
        vid = self.db.add_version(rid, config, d, note, base, trigger, due=due, base_config=cur["config"])
        if (draft := self.db.draft(rid)) and draft["config"] == config:
            self.db.delete_draft(rid)
            # a loaded config's switches wait for this change now
            if self.has_pending(rid):
                self.db.set_setting(f"pending_version:{rid}", vid)
            self.update_draft(rt)
        self._event(rt, "scheduled", {"version": vid, "due": due, "changes": len(d), "note": note})
        self._scheduled_changed(rt)
        return vid

    async def _on_router_now(self, rt: RouterRuntime, v: dict) -> tuple[dict, dict, list]:
        """The scheduled version made on the router's settings now: (cur, config, conflicts)."""
        cur = await self.config(rt.id)
        if cur["fingerprint"] == v["fingerprint_before"] or v.get("base_config") is None:
            return cur, v["config"], []
        config, conflicts = podkop.rebase(v["base_config"], v["config"], cur["config"])
        return cur, config, conflicts

    async def run_scheduled(self, vid: int) -> dict:
        """Applies a scheduled change now (its time came, or "Apply now"):
        only what it changes, on top of the router's settings now."""
        v = self.db.version(vid)
        if not v or v["state"] != "scheduled":
            raise AgentError("bad_request", "this change is not scheduled any more")
        rt = self.get(v["router_id"])
        cur, config, conflicts = await self._on_router_now(rt, v)
        if self.db.version(vid)["state"] != "scheduled":       # cancelled meanwhile
            raise AgentError("bad_request", "this change is not scheduled any more")
        if conflicts:
            msg = "the router's settings changed since it was scheduled: " + "; ".join(conflicts)
            self.db.update_version(vid, state="rejected", message=msg, details={"code": "config_changed"})
            self._event(rt, "schedule_failed", {"version": vid, "message": msg})
            self._scheduled_changed(rt)
            return {"version": vid, "state": "rejected"}
        d = podkop.diff(cur["config"], config)
        self.db.update_version(vid, config=config, diff=d, t=time.time(), fingerprint_before=cur["fingerprint"],
                               state="pending" if d else "unchanged",
                               message=None if d else "the router already had these settings")
        self._scheduled_changed(rt)
        if not d:
            return {"version": vid, "state": "unchanged"}
        try:
            return await self._send(rt, vid, cur["fingerprint"], config)
        except AgentError as e:
            if e.code == "unreachable":     # nothing was sent: it waits on, _run_due gives up after the grace time
                self.db.update_version(vid, state="scheduled", message=None)
                self._scheduled_changed(rt)
            else:
                self._event(rt, "schedule_failed", {"version": vid, "message": e.message})
            raise

    async def _run_due(self) -> None:
        """Scheduled changes whose time came; a router away or busy is tried
        again every 30 s for SCHEDULE_GRACE, then the change fails."""
        now = time.time()
        for v in self.db.q("SELECT id, router_id, due FROM versions WHERE state = 'scheduled' AND due <= ? "
                           "ORDER BY due, id", now):
            rt = self.routers.get(v["router_id"])
            if rt is None:
                continue
            try:
                await self.run_scheduled(v["id"])
            except AgentError as e:
                if self.db.version(v["id"])["state"] != "scheduled":
                    continue                    # it failed on the router: run_scheduled told already
                # the router away, busy or answering oddly for a moment (rpcd restarting)
                if e.code in (*self.AGAIN_CODES, "podkop", "bad_answer") and now - v["due"] < SCHEDULE_GRACE:
                    continue
                msg = f"not applied: {e.message}"
                self.db.update_version(v["id"], state="failed", message=msg)
                self._event(rt, "schedule_failed", {"version": v["id"], "message": msg})
                self._scheduled_changed(rt)

    async def cancel_scheduled(self, vid: int, to_draft: bool = False) -> None:
        """Drops a scheduled change; to_draft: it becomes the draft again, made
        on the router's settings now."""
        v = self.db.version(vid)
        if not v or v["state"] != "scheduled":
            raise AgentError("bad_request", "this change is not scheduled any more")
        rt = self.get(v["router_id"])
        if to_draft:
            if self.db.draft(rt.id):
                raise AgentError("draft_exists", "there is a draft already: apply or discard it first")
            cur, config, conflicts = await self._on_router_now(rt, v)
            if conflicts:
                raise AgentError("config_changed", "the router's settings changed since it was scheduled: " + "; ".join(conflicts))
            self.db.set_draft(rt.id, config, cur["fingerprint"], base_config=cur["config"])
        if self.db.get_setting(f"pending_version:{rt.id}") == vid:
            if to_draft:        # they go with the draft again
                self.db.set_setting(f"pending_version:{rt.id}", None)
            else:
                self.drop_pending(rt.id)
        if to_draft:
            self.update_draft(rt)
        self.db.update_version(vid, state="cancelled", message="moved back to the draft" if to_draft else "cancelled")
        self._event(rt, "schedule_cancelled", {"version": vid, "to_draft": to_draft})
        self._scheduled_changed(rt)

    def _background_task(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    def _background(self, rt: RouterRuntime, coro) -> asyncio.Task:
        """A task of the router's, stopped with it."""
        task = asyncio.create_task(coro)
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        rt.tasks.append(task)
        task.add_done_callback(lambda t: t in rt.tasks and rt.tasks.remove(t))
        return task

    def _follow_job(self, rt: RouterRuntime, vid: int, job: str) -> None:
        task = asyncio.create_task(self._track_job(rt, vid, job))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        rt.tasks.append(task)               # stopped with the router
        task.add_done_callback(lambda t: t in rt.tasks and rt.tasks.remove(t))

    def _resume(self) -> None:
        """After a restart (or a restore): follow the changes and probe runs
        the router may still be busy with; the agent keeps their state."""
        for v in self.db.q("SELECT id, router_id, job FROM versions WHERE state IN ('pending', 'running')"):
            rt = self.routers.get(v["router_id"])
            if rt and v["job"]:
                self._follow_job(rt, v["id"], v["job"])
            else:
                self.db.update_version(v["id"], state="unknown",
                                       message="the manager restarted while sending this change; check the router")
        # a loaded config's switches whose tries a restart cut short: the change they waited
        # for is on the router already (no draft, no scheduled change), so now, not with
        # whatever draft comes next
        for rt in self.routers.values():
            if self.has_pending(rt.id) and not self.db.draft(rt.id) and self.db.get_setting(f"pending_version:{rt.id}") is None:
                self.after_apply_now(rt)
        for r in self.db.q("SELECT id, router_id, trigger, sections, ran_on FROM probe_runs WHERE state = 'running'"):
            rt = self.routers.get(r["router_id"])
            # a probe run on this server ended with it (also one moved here for the router's memory)
            if rt and r["router_id"] not in self.probes and r["ran_on"] != "manager":
                sections = set(json.loads(r["sections"])) if r["sections"] else None
                self.probes[rt.id] = asyncio.create_task(self._track_probe(rt, r["id"], r["trigger"], sections))
            else:
                self.db.finish_probe_run(r["id"], "failed", {}, None)

    async def _track_job(self, rt: RouterRuntime, vid: int, job: str) -> dict | None:
        """Follows the job; whatever goes wrong here, the version ends (a draft
        is never left "applying" until the manager restarts)."""
        try:
            return await self._track_job_steps(rt, vid, job)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a background task: nobody else would see it
            log.exception("following change #%s on %s", vid, rt.row["host"])
            data = {"state": "unknown", "message": f"the manager lost track of this change ({e}): look at the router's settings"}
            if (self.db.version(vid) or {}).get("state") in ("pending", "running"):
                self.db.update_version(vid, state="unknown", message=data["message"], details=data)
            self._job_ended(rt, vid, "unknown", data)
            self.publish({"type": "job", "router_id": rt.id, "version": vid, "job": data})
            return data

    async def _track_job_steps(self, rt: RouterRuntime, vid: int, job: str) -> dict | None:
        deadline = time.time() + 600
        data, lost = None, 0
        while time.time() < deadline:
            if self.db.version_state(vid) in ("pending", "running"):
                v = {"state": "running"}
            else:
                v = self.db.version(vid) or {}
            if v.get("state") not in ("pending", "running"):
                # ended by the router's own word meanwhile (apply_interrupted after a reboot)
                data = dict(v.get("details") or {}, state=v.get("state"), message=v.get("message"))
                await self._fresh_config(rt)
                self._job_ended(rt, vid, v.get("state") or "unknown", data)
                self.publish({"type": "job", "router_id": rt.id, "version": vid, "job": data})
                return data
            try:
                # short waits, so the browser sees checking -> restarting -> done
                data = await rt.agent.call("job", job, "2", timeout=30) or {}
                lost = 0
            except AgentError as e:
                log.info("job %s on %s: %s", job, rt.row["host"], e.message)
                # the router forgot the job (jobs live in its RAM): it rebooted, and its
                # apply_interrupted event says how; without one, it is unknown after 30 s
                lost = lost + 1 if e.code == "not_found" else 0
                if lost >= 6:
                    data = {"state": "unknown", "message": "the router has no record of this change any more (it restarted?): "
                                                         "look at its settings and the events in History"}
                    break
                await asyncio.sleep(5)
                continue
            if data.get("state") in FINAL_JOB_STATES:
                break
            self.publish({"type": "job", "router_id": rt.id, "version": vid, "job": data})
        state = (data or {}).get("state", "unknown")
        if state not in FINAL_JOB_STATES:
            state = "unknown"
        if (self.db.version(vid) or {}).get("state") in ("pending", "running"):
            self.db.update_version(vid, state=state, message=(data or {}).get("message", "no answer from the router"),
                                   details=data)
        # the draft is done with (or kept) before the browser hears the end: a page that
        # reloads then must not find the applied draft still there
        await self._fresh_config(rt)
        self._job_ended(rt, vid, state, data)
        self.publish({"type": "job", "router_id": rt.id, "version": vid, "job": dict(data or {}, state=state)})
        return data

    async def _fresh_config(self, rt: RouterRuntime) -> None:
        """The router's settings now, read after a change ended: a poll during
        the change may have stored the new ones, which a revert took back.
        Unread, nothing is decided on the old copy (the next poll reads it)."""
        try:
            await self.config(rt.id)
        except (AgentError, KeyError, TypeError):      # (an answer without settings: unread too)
            rt.config, rt.names_fp = None, ""

    def _job_ended(self, rt: RouterRuntime, vid: int, state: str, data: dict | None) -> None:
        """A change ended on the router: History, alerts, the draft, the
        switches waiting for it."""
        version = self.db.version(vid) or {}
        # ("reverted" has the router's own event)
        if state in ("rejected", "failed", "unknown") and (version.get("trigger") != "web" or version.get("due")):
            self._event(rt, "change_not_applied", {"version": vid, "state": state, "trigger": version.get("trigger"),
                                                   "message": (data or {}).get("message", "no answer from the router")})
        carried = self.db.get_setting(f"pending_version:{rt.id}") == vid
        if state in OK_JOB_STATES:
            if version.get("trigger") == "web" and not version.get("due"):
                self._set_undone(rt, None)
            # the draft that was applied is done with
            draft = self.db.draft(rt.id)
            if draft and version and not podkop.diff(draft["config"], version["config"]):
                self._draft_done(rt)
            if carried:
                self.db.set_setting(f"pending_version:{rt.id}", None)
                if self.has_pending(rt.id):
                    self.after_apply_now(rt)
        else:
            if version.get("trigger") == "web" or version.get("due"):
                self._set_undone(rt, {"version": vid, "state": state, "t": time.time(),
                                      "message": (data or {}).get("reason") or (data or {}).get("message") or ""})
            if carried:
                self.drop_pending(rt.id)
                self._event(rt, "settings_failed", {"done": [], "failed": [f"change #{vid} did not stay on the router, "
                                                                            "so its switches were not set"]})
        # the draft is recounted now that nothing runs (it may move onto the new settings)
        self.update_draft(rt)
        self.publish({"type": "router", "router": rt.snapshot()})
        rt.wake.set()

    async def wait_version(self, vid: int, timeout: float = 600) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            if self.db.version_state(vid) not in ("pending", "running"):
                return self.db.version(vid)
            await asyncio.sleep(2)
        return self.db.version(vid)

    # --- probe ----------------------------------------------------------------------------
    async def start_probe(self, rid: int, trigger: str = "manual") -> int:
        rt = self.get(rid)
        ps = self.db.probe_settings(rid)
        links = self.link_keys(rid)         # single links are tested like the subscriptions' servers
        if not ps.get("keys") and not links:
            raise AgentError("no_keys", "add your keys (subscription URLs or links) first")
        if rid in self.probes and not self.probes[rid].done():
            raise AgentError("busy", "a probe is already running")
        rt.probe_cache = None
        # a self-heal probe is for the rules down now; one that goes down while it runs gets its own
        sections = set(rt.heal_sections) if trigger == "heal" else None
        options = self.probe_options(rid, sections, heal=trigger == "heal")
        if trigger == "heal":
            # quick: the dead rules' countries, pings only; speeds are checked at the next nightly run
            options += ["-q", "--no-speed"]
        agent = [int(x) for x in (((rt.status or {}).get("agent") or {}).get("version") or "0").split(".") if x.isdigit()]
        # a router short of memory tests its servers here instead (the probe starts a sing-box with
        # every server on the router; out of memory there means a sing-box crash and the failsafe)
        mem = (((rt.status or {}).get("router") or {}).get("mem_free"))
        where = ps.get("test_from")
        if where != "manager" and isinstance(mem, (int, float)) and mem < LOW_MEM_MB and agent >= [0, 4, 0] \
                and not self.local_probe_missing():
            where = "manager"
            self._event(rt, "probe_on_manager", {"mem_free": mem, "message": f"the router has {mem:g} MB free: servers are tested on this server through it"})
        if where == "manager":
            if why := self.local_probe_missing():
                raise AgentError("no_engine", f"this server can't test servers: {why}")
            if agent < [0, 4, 0]:
                raise AgentError("old_agent", "the router's podkop-agent is too old to test servers here: reinstall it")
            run_id = self.db.add_probe_run(rid, trigger, ps["keys"], sorted(sections) if sections else None, "manager")
            self.probes[rid] = asyncio.create_task(self._run_local_probe(rt, run_id, trigger, options, sections))
            self.publish({"type": "probe", "router_id": rid, "state": "running", "run": run_id})
            return run_id
        if ps.get("fix_fingerprint") and agent >= [0, 3, 1]:
            options.append("--fix-fingerprint")    # test them as they will be used
        if links and not ps.get("keys") and agent < [0, 10, 0]:
            raise AgentError("old_agent", "the router's podkop-agent is too old to test single links: update it")
        try:
            await rt.agent.call("probe-start", payload={"keys": ps["keys"], "links": links, "options": options}, timeout=30)
        except AgentError as e:
            # no answer in time, but the router may have started it: then it is followed like any other
            if e.code != "timeout" or (await rt.agent.call("probe-status", timeout=30)).get("state") != "running":
                raise
        run_id = self.db.add_probe_run(rid, trigger, ps["keys"], sorted(sections) if sections else None)
        self.probes[rid] = asyncio.create_task(self._track_probe(rt, run_id, trigger, sections))
        self.publish({"type": "probe", "router_id": rid, "state": "running", "run": run_id})
        return run_id

    async def _track_probe(self, rt: RouterRuntime, run_id: int, trigger: str, sections: set | None = None) -> None:
        st: dict = {}
        end = time.time() + 3 * 3600
        while time.time() < end:
            await asyncio.sleep(15)
            try:
                st = await rt.agent.call("probe-status", timeout=30)
            except AgentError:
                continue
            rt.probe_cache = (time.time(), st)
            self.publish({"type": "probe", "router_id": rt.id, "state": st.get("state"), "run": run_id})
            if st.get("state") != "running":
                break
        await self._finish_probe(rt, run_id, trigger, st, sections)

    async def _finish_probe(self, rt: RouterRuntime, run_id: int, trigger: str, st: dict, sections: set | None = None) -> None:
        """Never leaves the run "running": whatever goes wrong here, it ends as failed, with an event."""
        try:
            await self._finish_probe_run(rt, run_id, trigger, st, sections)
        except Exception as e:  # noqa: BLE001
            log.exception("probe run %s of %s", run_id, rt.row["host"])
            self.db.finish_probe_run(run_id, "failed", None, None)
            if rt.local_probe and rt.local_probe.get("state") == "running":
                rt.local_probe["state"] = "failed"
            self._event(rt, "probe_failed", {"trigger": trigger, "message": f"the manager could not read its result: {e!r}"[:300]})
            self.publish({"type": "probe", "router_id": rt.id, "state": "failed", "run": run_id})
        if trigger == "heal":
            rt.heal_sections -= sections or set(rt.heal_sections)
            if rt.heal_sections:            # rules that went down while it ran: their countries were not tested
                self.probes.pop(rt.id, None)        # (this runs in the ending probe's own task: it would be "already running")
                try:
                    await self.start_probe(rt.id, "heal")
                except AgentError as e:
                    self._event(rt, "heal_probe_failed", {"message": e.message})

    async def _finish_probe_run(self, rt: RouterRuntime, run_id: int, trigger: str, st: dict, sections: set | None) -> None:
        state = st.get("state", "unknown")
        if state not in ("done", "failed"):
            state = "failed"            # still running after 3 hours, or no answer at all
        vid = None
        ps = self.db.probe_settings(rt.id)
        if state == "done":
            await self._entry_ips(rt, st)
            for section, pick in self.auto_picks(rt.id, st).items():
                # (a self-heal probe tested only its rules' countries)
                if not pick["links"] and (trigger != "heal" or not sections or section in sections):
                    self._event(rt, "auto_rule_empty", {"section": section})
        if state == "done" and (trigger == "heal" or (trigger == "schedule" and ps.get("auto_apply"))):
            try:
                # a self-heal probe tested only its rules' countries: the other rules keep their servers
                vid = await self.apply_probe(rt.id, st, note="self-heal probe" if trigger == "heal" else "nightly probe",
                                             sections=(sections or None) if trigger == "heal" else None)
            except (AgentError, ValueError) as e:
                self._event(rt, "probe_apply_failed", {"message": str(e)})
        elif state != "done" and trigger in ("heal", "schedule"):
            last = next((x for x in reversed(st.get("log") or []) if x.strip()), "")
            if trigger == "heal":
                self._event(rt, "heal_probe_failed", {"message": last[:300] or "the probe failed"})
            else:       # nobody watches the nightly one
                self._event(rt, "probe_failed", {"trigger": "nightly", "message": last[:300] or "the probe failed or the router restarted"})
        self.db.finish_probe_run(run_id, state, st, vid)
        self.publish({"type": "probe", "router_id": rt.id, "state": state, "run": run_id})

    # --- the agent's update, from this manager's own router files ----------------------------
    async def upgrade_agent(self, rid: int) -> str:
        """Sends this manager's router files to the agent, which runs
        install.sh --upgrade with them as a job; returns the job id."""
        rt = self.get(rid)
        if rt.upgrade and not rt.upgrade.done():
            raise AgentError("busy", "an agent update is already running")
        if rt.connection_lock.locked():
            raise AgentError("busy", "a connection check is running; try again in a minute")
        files = {Path(f).name: (self.src / f).read_text() for f in AGENT_FILES}
        try:
            job = (await rt.agent.call("upgrade", payload={"files": files}, timeout=60))["job"]
        except AgentError as e:
            if e.code == "bad_request" and e.message == "unknown command upgrade":
                raise AgentError("manual", "this agent can't update itself yet: run the command on the router once") from None
            raise
        except (KeyError, TypeError):
            raise AgentError("error", "podkop-agent gave an unexpected answer") from None
        rt.upgrade = asyncio.create_task(self._track_upgrade(rt, job))
        self.jobs.add(rt.upgrade)
        rt.upgrade.add_done_callback(self.jobs.discard)
        return job

    async def _track_upgrade(self, rt: RouterRuntime, job: str) -> None:
        data: dict = {}
        async with rt.connection_lock:      # no connection check while the files change
            deadline = time.time() + 300
            while time.time() < deadline:
                try:
                    data = await rt.agent.call("job", job, "2", timeout=30) or {}
                except AgentError as e:
                    log.info("upgrade job %s on %s: %s", job, rt.row["host"], e.message)
                    await asyncio.sleep(3)
                    continue
                if data.get("state") in ("done", "failed"):
                    break
                self.publish({"type": "upgrade", "router_id": rt.id, "job": data})
            else:
                data = {"state": "failed", "message": "no answer about the update within 5 minutes"}
        if data.get("state") == "done":
            self._event(rt, "agent_upgraded", {"version": data.get("version") or ""})
        else:
            self._event(rt, "agent_upgrade_failed", {"message": data.get("message") or "the update failed"})
        self.publish({"type": "upgrade", "router_id": rt.id, "job": data})
        await self.refresh(rt)

    # --- probe on this server, through the router -------------------------------------------
    @property
    def probe_path(self) -> str:
        """PATH for podkop-probe here: the downloaded sing-box first."""
        return f"{self.key.parent / 'bin'}:{PROBE_PATH}"

    def download_engine(self) -> None:
        """Starts the download of podkop-engine's sing-box (once, kept in the data folder)."""
        if self.engine["state"] == "downloading":
            return

        async def go():
            try:
                await asyncio.to_thread(fetch_engine, self.key.parent / "bin" / "sing-box")
                self.engine = {"state": "", "error": ""}
            except (OSError, ValueError, KeyError, tarfile.TarError) as e:
                self.engine = {"state": "failed", "error": str(e) or type(e).__name__}
            self.publish({"type": "engine", **self.engine})
        self.engine = {"state": "downloading", "error": ""}
        task = asyncio.create_task(go())
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    def local_probe_missing(self) -> str:
        """What this server lacks to run podkop-probe itself ("" = nothing)."""
        if not shutil.which("sing-box", path=self.probe_path):
            return {"downloading": "podkop-engine is downloading…"}.get(
                self.engine["state"], "podkop-engine is not downloaded yet")
        miss = [p for p in ("sh", "curl", "jq") if not shutil.which(p, path=self.probe_path)]
        if miss:
            return f"{', '.join(miss)} not found (the Docker image has them)"
        if not self.forward_key.exists():
            return "no forwarding key"
        return ""

    def forward_public(self) -> str:
        import asyncssh
        return asyncssh.read_private_key(str(self.forward_key)).export_public_key().decode().strip()

    async def check_forward(self, rid: int) -> str:
        """Connects with the forwarding key and opens a connection through the
        router; returns the router's answer to that or raises AgentError."""
        rt = self.get(rid)
        return await check_forward(rt.row["host"], rt.row["port"], rt.row["host_key"], self.forward_key)

    async def _run_local_probe(self, rt: RouterRuntime, run_id: int, trigger: str, options: list,
                               sections: set | None = None) -> None:
        try:
            await self._local_probe(rt, run_id, options)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the run must end
            log.exception("probe of %s on this server", rt.row["host"])
            if rt.local_probe:
                rt.local_probe.update(state="failed", finished=_utc(), exit=1)
        await self._finish_probe(rt, run_id, trigger, self._local_status(rt) if rt.local_probe and rt.local_probe.get("dir") else {}, sections)

    async def _local_probe(self, rt: RouterRuntime, run_id: int, options: list) -> None:
        """The router builds the servers of the keys with podkop's parser
        (probe-nodes), podkop-probe tests them here with every connection
        going out through the router over SSH (the forwarding key)."""
        d = self.key.parent / "probe" / str(rt.id)
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)              # the servers' links and keys are in there
        for f in d.iterdir():
            f.unlink()
        rt.local_probe = lp = {"state": "running", "started": _utc(), "finished": "", "exit": None, "dir": d}
        rc, proc = 1, None
        try:
            with open(d / "log", "w") as out:
                ps = self.db.probe_settings(rt.id)
                try:
                    nodes = await rt.agent.call("probe-nodes", payload={
                        "keys": ps["keys"], "links": self.link_keys(rt.id),
                        "fix_fingerprint": bool(ps.get("fix_fingerprint"))}, timeout=600)
                except AgentError as e:
                    out.write(f"podkop-manager: the router could not read the keys: {e.message}\n")
                    nodes = None
                lines = [f"{n['link']}\t" + (json.dumps(n["outbound"], separators=(",", ":")) if n.get("outbound")
                                             else "!" + (n.get("why") or "podkop can't use it")) + "\n"
                         for n in nodes or [] if isinstance(n, dict) and n.get("link")]
                if nodes is not None and not lines:
                    out.write("podkop-manager: the keys have no servers\n")
                if lines:
                    (d / "nodes.txt").write_text("".join(lines))
                    out.flush()
                    proc = await asyncio.create_subprocess_exec(
                        "sh", str(self.src / "router" / "probe.sh"), "--no-apply", "--no-color",
                        "-o", str(d / "result.csv"), "--nodes", str(d / "nodes.txt"),
                        "--via", f"root@{rt.row['host']}:{rt.row['port']}", "--via-key", str(self.forward_key),
                        "--via-host-key", rt.row["host_key"], *options,
                        stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
                        cwd=d, env={**os.environ, "PATH": self.probe_path}, start_new_session=True)
                    try:
                        rc = await asyncio.wait_for(proc.wait(), PROBE_SECONDS)
                    except asyncio.TimeoutError:
                        proc.terminate()            # TERM: it stops its sing-box and cleans up
                        await proc.wait()
                        out.write("podkop-manager: the probe took longer than 3 hours\n")
                        rc = 1
        finally:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
            (d / "nodes.txt").unlink(missing_ok=True)
        lp.update(state="done" if rc == 0 else "failed", finished=_utc(), exit=rc)

    def _local_status(self, rt: RouterRuntime) -> dict:
        """Like the agent's probe-status, for the run on this server."""
        lp = rt.local_probe or {}
        d = lp["dir"]

        def read(name: str) -> str:
            try:
                return (d / name).read_text(errors="replace")
            except OSError:
                return ""
        return {"state": lp["state"], "started": lp["started"], "finished": lp["finished"], "exit": lp["exit"],
                "log": [x for x in read("log").splitlines() if x][-400:], "local": True,
                "rows": podkop.probe_csv_rows(read("result.csv"), read("result.csv.links"), read("result.csv.unlock")),
                "lists": {"main": [], "main_fallback": [], "youtube": [], "youtube_fallback": []}}

    async def probe_status(self, rt: RouterRuntime) -> dict:
        """The last probe run: the one on this server, or the router's."""
        if rt.local_probe:
            return self._local_status(rt)
        if self.db.probe_settings(rt.id).get("test_from") == "manager":
            last = next(iter(self.db.probe_runs(rt.id, 1)), None)
            return (self.db.probe_result(last["id"]) if last else None) or {"state": "none", "log": [], "rows": []}
        # pages ask for it on every event; the router is asked at most every 20 s
        # (a running probe is followed every 15 s anyway)
        if rt.probe_cache and time.time() - rt.probe_cache[0] < 20:
            return dict(rt.probe_cache[1])
        st = await rt.agent.call("probe-status", timeout=30)
        rt.probe_cache = (time.time(), st)
        return dict(st)

    def _event(self, rt: RouterRuntime, etype: str, data: dict) -> None:
        """An event of the manager itself, stored and sent like the router's."""
        self.db.add_event(rt.id, etype, data)
        if etype in ALERT_EVENTS:            # e.g. a scheduled change that was not applied
            rt.alert = {"type": etype, "t": time.time()}
        self._notify(rt, etype, data)
        self.publish({"type": "event", "router_id": rt.id, "event": etype, "data": data, "t": time.time()})

    # --- notifications -----------------------------------------------------------------------
    def _notify(self, rt: RouterRuntime | None, etype: str, data: dict) -> None:
        """rt None: about the manager itself."""
        settings = {**notify.DEFAULTS, **(self.db.get_setting("notify", {}) or {})}
        if not notify.configured(settings) or etype in (settings.get("off") or []):
            return
        message = notify.text(rt.row.get("name") or rt.row["host"] if rt else "podkop-manager", etype, data)
        if message:
            self._background_task(self.send_notification(settings, message, {**({"router": rt.row["host"]} if rt else {}),
                                                                             "event": etype, "data": data}, queue=True))

    async def send_notification(self, settings: dict, message: str, payload: dict | None = None, tries: int = 4,
                                queue: bool = False) -> list[str]:
        """Sent off the loop; a channel that failed (only that one) is tried
        again after 30 s, 2 min and 10 min: this server may reach the internet
        through the very router that is down. queue: then kept and sent when
        the channel works again (with its time), also when the manager stops
        before that (then maybe twice: a try cut short may have got through)."""
        def keep() -> None:
            q = (self.db.get_setting("notify_queue") or [])[-99:]
            self.db.set_setting("notify_queue", q + [{"t": time.time(), "message": message, "payload": payload,
                                                      "channels": sorted(errors)}])
        silent = notify.quiet_now(settings)
        errors: dict[str, str] = {}
        only = None
        for wait in (30, 120, 600, 0)[-tries:]:
            try:
                errors = await asyncio.to_thread(notify.send, settings, message, payload, only, silent)
                if not errors or not wait:
                    break
                only = set(errors)
                log.info("notification not sent (%s), again in %s s", "; ".join(errors.values()), wait)
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                if queue:
                    keep()
                raise
        if errors:
            log.warning("notification not sent: %s", "; ".join(errors.values()))
            if queue:
                keep()
        return list(errors.values())

    async def flush_notifications(self) -> None:
        """Alerts that could not be sent, now that a channel may work again (oldest first, with their time).
        One flush at a time (two would send them twice); alerts older than NOTIFY_KEEP go unsent."""
        async with self.flush_lock:
            await self._flush_notifications()

    async def _flush_notifications(self) -> None:
        q = self.db.get_setting("notify_queue") or []
        if not q:
            return
        old = [m for m in q if time.time() - m["t"] > NOTIFY_KEEP]
        if old:
            log.warning("%d late notifications older than %d h dropped", len(old), NOTIFY_KEEP // 3600)
        settings = {**notify.DEFAULTS, **(self.db.get_setting("notify", {}) or {})}
        left, fresh = [], [m for m in q if m not in old]
        for i, m in enumerate(fresh):
            when = dt.datetime.fromtimestamp(m["t"]).strftime("%d.%m %H:%M")
            errors = await asyncio.to_thread(notify.send, settings, f"(late, from {when}) {m['message']}", m.get("payload"),
                                             set(m.get("channels") or []) or None, notify.quiet_now(settings))
            if errors:
                left.append(dict(m, channels=sorted(errors)))
                if len(errors) == len(set(m.get("channels") or []) or notify.channels(settings)):
                    left += fresh[i + 1:]      # still cut off: the rest waits too
                    break
        # alerts queued while these were being sent stay
        sent_from = {(m["t"], m["message"]) for m in q}
        new = [m for m in (self.db.get_setting("notify_queue") or []) if (m["t"], m["message"]) not in sent_from]
        self.db.set_setting("notify_queue", left + new or None)

    def daily_summary(self) -> str:
        lines = []
        for rt in self.routers.values():
            groups = ((rt.status or {}).get("heal") or {}).get("groups") or {}
            down = sorted(k for k, g in groups.items() if g.get("reported"))
            last = self.db.one("SELECT state FROM probe_runs WHERE router_id = ? AND trigger = 'schedule' ORDER BY id DESC LIMIT 1", rt.id)
            lines.append(f"{rt.row.get('name') or rt.row['host']}: " + ("online" if rt.online else "OFFLINE")
                         + (f", down: {', '.join(down)}" if down else ", all rules up")
                         + (f", last nightly probe {last['state']}" if last else ""))
        return "Daily summary\n" + "\n".join(lines)

    def _lists_to_rules(self, rid: int) -> None:
        """Once: the probe's own main and YouTube lists of older versions become
        rules that take servers from the probe, with the same limits."""
        if self.db.get_setting(f"lists_to_rules:{rid}"):
            return
        self.db.set_setting(f"lists_to_rules:{rid}", True)
        ps = self.db.probe_settings(rid)
        if not ps.get("keys") and not self.db.probe_runs(rid):
            return
        opts = ps.get("options") or []
        max_ping, min_speed = podkop.probe_limits(opts)
        top = int(podkop._option(opts, "--top", 10))
        for section, youtube in ((ps.get("main_section"), ""), (ps.get("youtube_section"), "RU")):
            if section and not self.db.auto_rule(rid, section) and not (youtube and "--no-youtube" in opts):
                self.db.set_auto_rule(rid, section, podkop.check_auto_rule(
                    {"top": top, "fallback": 5, "max_ping": max_ping, "min_speed": min_speed, "youtube": youtube}))

    def auto_picks(self, rid: int, status: dict, widen: set | None = None) -> dict:
        """The servers of the last probe for each rule that takes them from it;
        with fix_fingerprint, REALITY links get a fingerprint new servers accept.
        widen: sections being healed, which take their fallback countries when
        nothing in their own works."""
        # never the servers of keys moved away from for their traffic limit
        if avoided := self._avoided_links(rid):
            status = dict(status, rows=[r for r in status.get("rows") or [] if not usage.key_of(avoided, r.get("link") or "")])
        # nor bad servers (their real connections failed in bursts: bad_burst)
        if bad := self.bad_servers(rid):
            status = dict(status, rows=[r for r in status.get("rows") or [] if podkop.server_key(r.get("link") or "") not in bad])
        # each server's key (a subscription, or a single link added as a key), for rules that take only
        # some keys; ids of keys removed since don't count, so a rule whose keys are all gone takes every key's servers again
        keys, rk = self.db.keys(rid), self.db.rule_keys(rid)
        subs, index = {k["id"] for k in keys}, usage.link_index(keys)
        ips = self.db.get_setting(f"entry_ips:{rid}", {}) or {}
        rows = [dict(r, key=usage.key_of(index, r.get("link") or ""),
                     entry_ip=r.get("entry_ip") or ips.get(podkop.link_host(r.get("link") or "")))
                for r in status.get("rows") or []]
        opts = self.db.get_setting(f"reliability:{rid}", reliability.DEFAULTS)
        health = self.db.get_setting(f"server_health:{rid}", {}) if opts["enabled"] and opts["auto_recover"] else {}
        health = {key: value for key, value in health.items() if time.time() - value.get("checked", 0) < 86400}
        rows = [dict(r, health=health.get(reliability.identity(r.get("link") or ""), {})) for r in rows]
        picks = {}
        for r in self.db.auto_rules(rid):
            rule = dict(r, keys=[k for k in rk.get(r["section"], []) if k in subs])
            pick = podkop.auto_pick(rows, rule)
            if not pick["links"] and widen and r["section"] in widen and (wide := podkop.widened(rule)):
                pick = podkop.auto_pick(rows, wide)
                pick["widened"] = bool(pick["links"])
            picks[r["section"]] = pick
        if self.db.probe_settings(rid).get("fix_fingerprint"):
            for p in picks.values():
                p["links"], p["fallback"] = ([podkop.fix_fingerprint(x) for x in p[k]] for k in ("links", "fallback"))
                for row in p["matched"] + p["fallback_rows"]:
                    row["link"] = podkop.fix_fingerprint(row["link"])
        return picks

    def _countries_to_rules(self, rid: int) -> None:
        """Once: the countries the probe page tested become the countries of
        the rules that took any country, so they keep getting the same servers."""
        if self.db.get_setting(f"countries_to_rules:{rid}"):
            return
        self.db.set_setting(f"countries_to_rules:{rid}", True)
        opts = self.db.probe_settings(rid).get("options") or []
        c = opts[opts.index("--countries") + 1] if "--countries" in opts[:-1] else "all"
        codes = list(podkop.EUROPE) if c.lower() in ("europe", "eu") else [] if c in ("all", "") else c.split(",")
        for r in self.db.auto_rules(rid):
            if codes and not r["countries"]:
                self.db.set_auto_rule(rid, r["section"], podkop.check_auto_rule(dict(r, countries=codes)))
        self.db.set_probe_settings(rid, options=[])

    def probe_options(self, rid: int, sections: set | None = None, heal: bool = False) -> list:
        """The probe's options for a run, from the rules (or only these
        sections' rules): their countries, the loosest limits, and the YouTube
        check if a rule needs it. Rules pick by exit country, so relays whose
        entry is elsewhere (e.g. whitelist bypasses entering in Russia) are
        tested too. A self-heal run also tests a rule's fallback countries."""
        rules = [r for r in self.db.auto_rules(rid) if sections is None or r["section"] in sections]
        if heal:
            rules = [podkop.widened(r) or r for r in rules]
        countries = sorted({c for r in rules for c in r["countries"]})
        out = ["--countries", ",".join(countries) if rules and all(r["countries"] for r in rules) else "all",
               "--no-entry-check"]
        if rules:
            out += ["--max-ping", str(max(r["max_ping"] for r in rules)),
                    "--min-speed", f"{min(r['min_speed'] for r in rules):g}"]
        if not any(r["youtube"] for r in rules):
            out.append("--no-youtube")
        asked = [u for u in podkop.UNLOCK if any(u in (r.get("unlock") or []) for r in rules)]
        # (an older podkop-probe on the router stops at an option it does not know)
        rt = self.routers.get(rid)
        ver = (((rt.status if rt else None) or {}).get("probe") or {}).get("version") or "0"
        new = tuple(int(x) for x in ver.split(".")[:2] if x.isdigit()) >= (1, 54)
        if asked and (new or self.db.probe_settings(rid).get("test_from") == "manager"):
            out += ["--unlock", ",".join(asked)]
        return out

    # --- a router that already runs podkop ---------------------------------------------------
    async def import_found(self, rid: int) -> None:
        """Right after a router is added: keep its podkop settings in Configs,
        and take the keys and lists podkop-probe uses there by itself into the
        manager. Nothing on the router changes."""
        if self.db.get_setting(f"imported:{rid}"):
            return
        rt = self.get(rid)
        await self.refresh(rt)
        try:
            cur = await self.config(rid)
        except AgentError as e:
            log.info("import from %s: %s", rt.row["host"], e.message)
            return
        if self.routers.get(rid) is not rt:
            return                  # removed meanwhile
        self.db.set_setting(f"imported:{rid}", True)
        name = f"{rt.row['name']}, as found {time.strftime('%Y-%m-%d %H:%M')}"
        version = (((rt.status or {}).get("podkop")) or {}).get("version") or ""
        with contextlib.suppress(ValueError):
            self.db.add_config(name, configs.check_config(cur["config"]), {}, f"{rt.row['name']}, when added", version)
        found = {"config": name, "keys": 0, "rules": []}
        try:
            pc = await rt.agent.call("probe-config", timeout=30) or {}
        except AgentError:           # an agent before 0.3.1
            pc = {}
        if self.routers.get(rid) is not rt:
            return
        if pc.get("saved"):
            keys = [k for k in pc.get("keys") or [] if k.startswith(("http://", "https://"))]
            if keys and not self.db.probe_settings(rid).get("keys"):
                self.db.set_probe_settings(rid, keys=keys)
                self.db.sync_sub_keys(rid, keys)
                found["keys"] = len(keys)
            found["rules"] = self._probe_rules_from(rid, cur["config"], pc)
        self._event(rt, "imported", found)

    def _probe_rules_from(self, rid: int, config: dict, pc: dict) -> list:
        """podkop-probe's own lists (its main and YouTube sections) as rules that
        take servers from the probe, with its countries and limits."""
        c = str(pc.get("countries") or "")
        countries = list(podkop.EUROPE) if c.lower() in ("europe", "eu") else [] if c in ("all", "") else c.split(",")
        names = {s["name"] for s in config["sections"] if s["type"] == "section"}
        base = {"countries": countries, "top": pc.get("top") or 10, "fallback": 5,
                "max_ping": pc.get("max_ping") or 700, "min_speed": pc.get("min_speed") or 40}
        made = []
        # podkop-probe's ad-free countries: one or more codes, or none for any country
        noads = str(pc.get("youtube_noads") or "").split()
        for section, youtube, used in ((pc.get("section"), "", pc.get("apply_to") in ("both", "main")),
                                       (pc.get("youtube_section"), noads[0].upper() if noads else "plays",
                                        pc.get("youtube") and pc.get("apply_to") in ("both", "youtube"))):
            if used and section in names and not self.db.auto_rule(rid, section):
                with contextlib.suppress(ValueError):
                    self.db.set_auto_rule(rid, section, podkop.check_auto_rule(dict(base, youtube=youtube)))
                    made.append(section)
        return made

    async def take_over_probe(self, rt: RouterRuntime) -> dict:
        """Turn off podkop-probe's own cron line; the manager runs it at that
        time (on the manager's clock) with its keys. Refused, with nothing
        changed, when the manager could not run it."""
        status = rt.status or {}
        cron = ((status.get("probe") or {}).get("cron") or "").split()
        if not (len(cron) >= 2 and cron[0].isdigit() and cron[1].isdigit() and int(cron[0]) < 60 and int(cron[1]) < 24):
            raise AgentError("bad_request", "the router's own run has no single daily time; "
                             "set the time in a rule's Nightly probe (Routing → Rules), then turn the router's run off")
        minutes = manager_minutes(int(cron[1]) * 60 + int(cron[0]), (status.get("router") or {}).get("utc_offset") or "")
        fields = {"auto_apply": 1, "schedule": f"{minutes // 60:02d}:{minutes % 60:02d}"}
        if not self.db.probe_settings(rt.id).get("keys"):
            # routers added before the manager took the probe's keys at once
            pc = await rt.agent.call("probe-config", timeout=30) or {}
            keys = [k for k in pc.get("keys") or [] if isinstance(k, str) and k.startswith(("http://", "https://"))]
            if not keys:
                raise AgentError("no_keys", "the router's podkop-probe has no keys the manager could use; add them in Keys and usage first")
            fields["keys"] = keys
        await rt.agent.call("probe-cron", "off", timeout=30)
        self.db.set_probe_settings(rt.id, **fields)
        if "keys" in fields:
            self.db.sync_sub_keys(rt.id, fields["keys"])
        rt.wake.set()
        return self.db.probe_settings(rt.id)

    def keep_rules(self, rid: int) -> None:
        """Before the first change of a router's probe rules or rules' keys and
        own servers since its last apply: remember them, so discarding the
        draft puts them back."""
        if self.db.get_setting(f"rules_base:{rid}") is None:
            self.db.set_setting(f"rules_base:{rid}", [
                {k: r[k] for k in r if k not in ("router_id", "section")} | {"section": r["section"]}
                for r in self.db.auto_rules(rid)])
        for name in ("rule_keys", "rule_links"):
            if self.db.get_setting(f"{name}_base:{rid}") is None:
                self.db.set_setting(f"{name}_base:{rid}", self.db.get_setting(f"{name}:{rid}") or {})

    def restore_rules(self, rid: int) -> None:
        """Discard: the probe rules and rules' keys and own servers as they were before the draft."""
        for name in ("rule_keys", "rule_links"):
            if (kept := self.db.get_setting(f"{name}_base:{rid}")) is not None:
                self.db.set_setting(f"{name}:{rid}", kept)
                self.db.set_setting(f"{name}_base:{rid}", None)
        base = self.db.get_setting(f"rules_base:{rid}")
        if base is None:
            return
        for r in self.db.auto_rules(rid):
            self.db.delete_auto_rule(rid, r["section"])
        for r in base:
            self.db.set_auto_rule(rid, r["section"], podkop.check_auto_rule(r))
        self.db.set_setting(f"rules_base:{rid}", None)

    def load_config(self, rid: int, saved: dict) -> dict:
        """A saved config as the router's new draft: its rules that take
        servers from the probe replace the router's for those sections, and
        get the last probe's servers right away (when it is less than a day old)."""
        config = saved["config"]
        self.keep_rules(rid)
        for s in config["sections"]:
            if s["type"] != "section":
                continue
            if s["name"] in saved["rules"]:
                self.db.set_auto_rule(rid, s["name"], saved["rules"][s["name"]])
            else:
                self.db.delete_auto_rule(rid, s["name"])
        rt = self.get(rid)
        if saved["rules"] and (last := self.db.last_probe_result(rid)):
            if time.time() - self.db.last_probe_finished(rid) <= STALE_PICKS:
                with contextlib.suppress(ValueError):
                    config = self.probe_config(rid, {"config": config}, last)
            else:
                self._event(rt, "stale_probe_not_used", {"message": "the last probe is older than a day: the file's "
                                                         "servers are kept; run the probe to pick new ones"})
        fp = (rt.status or {}).get("fingerprint") or ""
        self.db.set_draft(rid, config, fp, base_config=(rt.config or {}).get("config") if (rt.config or {}).get("fingerprint") == fp else None)
        self.db.set_setting(f"pending_version:{rid}", None)
        # the router's switches: set once this draft is applied (the router needs the rules first)
        self.db.set_setting(f"router_pending:{rid}", saved.get("router") or None)
        self.update_draft(rt)
        self.publish({"type": "router", "router": rt.snapshot()})
        return config

    def after_apply_now(self, rt: RouterRuntime) -> None:
        """The loaded config's switches, in the background (events tell how it went);
        one at a time per router."""
        if getattr(rt, "after_task", None) and not rt.after_task.done():
            return
        task = rt.after_task = asyncio.create_task(self._after_apply(rt))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    # an agent answer worth another try a little later: the router is busy (an
    # apply, a probe) or away for a moment
    AGAIN_CODES = ("busy", "unreachable", "timeout")
    AFTER_APPLY_WAITS = (30, 120, 600)

    async def _after_apply(self, rt: RouterRuntime) -> None:
        """Kept in the database until set: a busy or unreachable router is tried
        again after 30 s, 2 and 10 minutes; then what is left is reported."""
        for wait in (0, *self.AFTER_APPLY_WAITS):
            if wait:
                await asyncio.sleep(wait)
            last = wait == self.AFTER_APPLY_WAITS[-1]
            again = await self._router_after_apply(rt, last)
            if not again:
                return

    async def _router_after_apply(self, rt: RouterRuntime, last: bool = True) -> bool:
        """A loaded config's kill switches, Protected rules, self-heal off and
        nightly probe settings (the router's lists are replaced; what the
        file leaves out stays). Each one on its own: one refused, the others
        go on. -> True when some wait for another try."""
        part = self.db.get_setting(f"router_pending:{rt.id}") or {}
        if not part:
            return False
        done, failed, left = [], [], {}
        if "probe" in part and part["probe"]:
            self.db.set_probe_settings(rt.id, **part["probe"])
            done.append("nightly probe")
        for key, command, what in (("heal_off", "heal-off", "self-heal off"), ("protected", "protect", "Protected"),
                                   ("kill_switch", "strict", "kill switch")):
            if key not in part:
                continue
            try:
                await rt.agent.call(command, payload={"sections": part[key]}, timeout=60)
                done.append(f"{what}: {', '.join(part[key]) or 'none'}")
            except AgentError as e:
                if e.code in self.AGAIN_CODES and not last:
                    left[key] = part[key]
                else:
                    failed.append(f"{what}: {e.message}")
        self.db.set_setting(f"router_pending:{rt.id}", left or None)
        with contextlib.suppress(AgentError):
            await self.refresh(rt)
        if done or failed:
            self._event(rt, "settings_failed" if failed else "settings_on",
                        {"done": done, "failed": failed, **({"later": sorted(left)} if left else {})})
        return bool(left)

    # --- URLTest rules that take every server of their keys (keys chosen, no probe) -----------
    def link_keys(self, rid: int) -> list:
        """The single links added as keys of their own, for the probe."""
        return [k["url"] for k in self.db.keys(rid) if k["kind"] == "link"]

    def sub_links(self, rid: int) -> list:
        """The router's keys, each with its servers podkop can build (with the
        chrome fingerprint, if the probe uses it): a subscription's list, or
        the single link a key is."""
        fix = self.db.probe_settings(rid).get("fix_fingerprint")
        return [{"id": k["id"], "label": usage.key_label(k), "kind": k["kind"],
                 "links": [podkop.fix_fingerprint(x) if fix else x for x in (k["links"] if k["kind"] == "sub" else [k["url"]])
                           if podkop.link_protocol(x) in podkop.PROTOCOLS]}
                for k in self.db.keys(rid)]

    def key_rule_links(self, rid: int, repeats: bool = False) -> dict:
        """{section: links} of the rules that take every server of their keys:
        the keys' servers, then the rule's own servers, each once (repeats: as
        often as they are listed). Rules that take links from the probe use
        their keys there instead."""
        subs = {k["id"]: k["links"] for k in self.sub_links(rid)}
        probe, own = {r["section"] for r in self.db.auto_rules(rid)}, self.db.rule_links(rid)
        out = {}
        for section, ids in self.db.rule_keys(rid).items():
            if section in probe:
                continue
            seen, links = set(), []
            for x in [x for i in ids for x in subs.get(i, [])] + own.get(section, []):
                if repeats or usage.norm(x) not in seen:
                    seen.add(usage.norm(x))
                    links.append(x)
            out[section] = links
        return out

    async def sync_key_rules(self, rt: RouterRuntime) -> None:
        """When a provider changed its servers, the rules that take every
        server of its key get the new list (with their own servers) on the
        router (once per list, so a failed apply is not tried again and
        again), and an open draft gets it too, so applying the draft doesn't
        put the old servers back. Not rules whose keys or own servers were
        changed in a draft not applied yet."""
        def unchanged(s: str) -> bool:
            return all((base := self.db.get_setting(f"{name}_base:{rt.id}")) is None
                       or base.get(s) == (self.db.get_setting(f"{name}:{rt.id}") or {}).get(s)
                       for name in ("rule_keys", "rule_links"))
        wanted = {s: links for s, links in self.key_rule_links(rt.id).items() if links and unchanged(s)}
        if not wanted:
            return
        cur = await self.config(rt.id)
        new = json.loads(json.dumps(cur["config"]))
        secs = podkop.sections_by_name(new)
        synced = self.db.get_setting(f"keys_synced:{rt.id}") or {}
        listed = self.key_rule_links(rt.id, repeats=True)
        changed = []

        # without a REALITY link's sni, which a panel may pick anew at every read. Lists, not sets: a server
        # more or less counts, also one that differs only by its sni
        def servers(links: list) -> list:
            return sorted(usage.norm(x, loose=True) for x in links)
        for name, links in wanted.items():
            o = (secs.get(name) or {}).get("options") or {}
            if (o.get("connection_type") or "proxy") != "proxy" or o.get("proxy_config_type") != "urltest":
                continue
            # (remembered with the repeats: whether two keys' links to one server look the same can differ at every
            # read; what a manager before 1.71 remembered still has sni, sid and spx)
            all_ = servers(listed[name])
            if servers(links) != servers(_list(o.get("urltest_proxy_links"))) and all_ != servers(synced.get(name) or []):
                o["urltest_proxy_links"] = links
                changed.append(name)
            synced[name] = all_
        if changed:
            rk, labels = self.db.rule_keys(rt.id), {k["id"]: k["label"] for k in self.sub_links(rt.id)}
            names = sorted({labels[i] for s in changed for i in rk.get(s, []) if i in labels})
            try:
                await self.apply(rt.id, cur["fingerprint"], new, f"new servers of {', '.join(names)}: {', '.join(changed)}", "keys")
                if d := self.db.draft(rt.id):
                    ds = podkop.sections_by_name(d["config"])
                    for name in changed:
                        if name in ds:
                            ds[name].setdefault("options", {})["urltest_proxy_links"] = wanted[name]
                    self.db.set_draft(rt.id, d["config"], d["base"])
                    self.update_draft(rt)
                    self.publish({"type": "router", "router": rt.snapshot()})
            except (AgentError, ValueError) as e:
                self._event(rt, "keys_sync_failed", {"message": str(e)})
        self.db.set_setting(f"keys_synced:{rt.id}", synced)

    def _avoided_links(self, rid: int) -> dict:
        """Links of the keys that passed their traffic threshold and are set to
        move rules to other keys, as a part of usage.link_index."""
        now, keys = time.time(), self.db.keys(rid)
        ids = {k["id"] for k in keys if k["action"] == "avoid" and (k["acted_until"] or 0) > now}
        # (these keys first: a link that another key has too is theirs)
        index = usage.link_index(sorted(keys, key=lambda k: k["id"] not in ids))
        return {link: kid for link, kid in index.items() if kid in ids}

    def probe_config(self, rid: int, cur: dict, status: dict, sections: set | None = None) -> dict:
        """The router's config with the probe's lists and the rules by country
        (or only these sections' rules) filled in, without the servers of keys
        moved away from; ValueError when nothing would change."""
        picks = {k: v for k, v in self.auto_picks(rid, status, widen=sections).items() if sections is None or k in sections}
        if not any(p["links"] for p in picks.values()):
            raise ValueError("the probe found no server for any rule")
        return podkop.merge_probe(cur["config"], picks)

    # --- self-heal: a URLTest group whose servers all fail -------------------------------------
    async def _entry_ips(self, rt: RouterRuntime, st: dict) -> None:
        """Each probe row's server IP (resolved on the router, where podkop's
        fake DNS answers are skipped), for picks spread across networks."""
        rows = st.get("rows") or []
        hosts = {podkop.link_host(r.get("link") or "") for r in rows if not r.get("entry_ip")} - {""}
        ips = {h: h for h in hosts if podkop.entry_net(h)}
        todo = sorted(hosts - set(ips))
        if todo:
            with contextlib.suppress(AgentError):        # an older agent: picks as before
                got = await rt.agent.call("resolve", payload={"hosts": todo[:400]}, timeout=300)
                if isinstance(got, dict):
                    ips.update({h: ip for h, ip in got.items() if isinstance(ip, str)})
        for r in rows:
            if not r.get("entry_ip") and (ip := ips.get(podkop.link_host(r.get("link") or ""))):
                r["entry_ip"] = ip
        # kept for every later look at this run (Overview, preview, rules), which reads it again without them
        self.db.set_setting(f"entry_ips:{rt.id}", {h: ip for h, ip in ips.items() if podkop.entry_net(ip)})

    def heal_links(self, rid: int, section: str, current: dict | None) -> list:
        """Servers the section had in earlier applied versions and has not now,
        newest first: the router's last configs that worked."""
        def links(cfg: dict) -> list:
            o = podkop.sections_by_name(cfg).get(section, {}).get("options", {})
            out = []
            for k in ("urltest_proxy_links", "urltest_fallback_links"):
                v = o.get(k) or []
                out += v if isinstance(v, list) else [v]
            return out
        avoided = self._avoided_links(rid)
        have = {x.split("#", 1)[0] for x in links(current or {"sections": []})}
        out: list = []
        for cfg in self.db.applied_configs(rid):
            for link in links(cfg):
                ident = link.split("#", 1)[0]
                if ident not in have and not usage.key_of(avoided, link):
                    have.add(ident)
                    out.append(link)
                if len(out) >= HEAL_LINKS:
                    return out
        return out

    async def heal(self, rt: RouterRuntime, data: dict) -> None:
        """A group is down on the router (it borrowed what it could from other
        groups already): lend it the servers of earlier versions when it found
        none, and run the probe, whose servers are applied when it is done."""
        section = str(data.get("section") or "")
        if not section:
            return
        if not data.get("borrowed"):
            async with rt.heal_lock:            # one reload at a time on the router
                for attempt in range(4):
                    try:
                        cfg = await self.config(rt.id)
                        if links := self.heal_links(rt.id, section, cfg["config"]):
                            await rt.agent.call("heal-links", payload={
                                "section": section, "fingerprint": cfg["fingerprint"], "links": links}, timeout=120)
                        break
                    except AgentError as e:
                        if e.code in ("busy", "conflict") and attempt < 3:
                            await asyncio.sleep(HEAL_RETRY_SECONDS)     # an apply or another group's reload
                            continue
                        self._event(rt, "heal_links_failed", {"section": section, "message": e.message})
                        break
        if not self.db.auto_rule(rt.id, section):
            self._event(rt, "heal_no_probe", {"section": section, "message": "no rule takes this section's servers from the probe"})
            return
        rt.heal_sections.add(section)       # the next self-heal probe is for this rule too
        if rt.id in self.probes and not self.probes[rt.id].done():
            return
        if time.time() - (self.db.get_setting(f"heal_probe:{rt.id}") or 0) < HEAL_PROBE_SECONDS:
            return
        self.db.set_setting(f"heal_probe:{rt.id}", time.time())
        try:
            await self.start_probe(rt.id, "heal")
        except AgentError as e:
            self._event(rt, "heal_probe_failed", {"section": section, "message": e.message})

    async def apply_probe(self, rid: int, status: dict, note: str, sections: set | None = None) -> int:
        cur = await self.config(rid)
        new = self.probe_config(rid, cur, status, sections)
        return (await self.apply(rid, cur["fingerprint"], new, note, "probe"))["version"]

    # --- keys and usage --------------------------------------------------------------------
    async def _usage_loop(self, rt: RouterRuntime) -> None:
        last = 0.0
        while True:
            await asyncio.sleep(TRAFFIC_SECONDS)
            if not rt.online:
                continue
            try:
                await self.read_traffic(rt)
                if time.time() - last >= USAGE_SECONDS:
                    last = time.time()
                    await self.read_usage(rt)
                    await self.sync_key_rules(rt)
            except AgentError as e:
                log.info("usage %s: %s", rt.row["host"], e.message)
            except Exception:  # noqa: BLE001 - keep counting whatever happens
                log.exception("usage %s", rt.row["host"])
            try:
                await self.check_usage(rt)
            except Exception:  # noqa: BLE001
                log.exception("usage check %s", rt.row["host"])

    async def read_usage(self, rt: RouterRuntime) -> None:
        """Each subscription's usage header and server list, fetched on the router."""
        keys = {k["url"]: k for k in self.db.keys(rt.id) if k["kind"] == "sub"}
        if not keys:
            return
        now = time.time()
        for r in await rt.agent.call("sub-info", payload={"keys": list(keys)}, timeout=300) or []:
            k = keys.get(r.get("url"))
            if not k:
                continue
            fields = {"title": usage.parse_title(r.get("title") or ""), "why": r.get("why") or ""}
            if r.get("links"):
                fields["links"] = r["links"]
            self.db.update_key(k["id"], **fields)
            if info := usage.parse_userinfo(r.get("usage") or ""):
                self.db.add_key_usage(k["id"], now, info["used"], info["total"], info["expire"])

    async def read_traffic(self, rt: RouterRuntime) -> None:
        """The bytes per server since the last read, stored by hour, key and rule."""
        cur = await rt.agent.call("traffic", timeout=30)
        last = self.db.get_setting(f"traffic:{rt.id}")
        self.db.set_setting(f"traffic:{rt.id}", cur)
        if not last or not rt.config:
            return
        same = last.get("since") == cur.get("since")
        index = usage.link_index(self.db.keys(rt.id))
        hour = int(time.time() // 3600 * 3600)
        if "links" in cur:
            # agent 0.3.0+: counted per "<rule>\t<link>" when the bytes went through, so a
            # reorder of the servers doesn't move bytes to another server
            totals, base = cur["links"] or {}, (last.get("links") or {}) if same else {}
            where = {k: tuple(k.split("\t", 1)) for k in totals if "\t" in k}
        else:
            totals, base = cur.get("servers") or {}, (last.get("servers") or {}) if same else {}
            where = podkop.tag_links(rt.config["config"])
        for k, total in totals.items():
            n = total - base.get(k, 0)
            if n < 0:
                n = total
            if n > 0 and k in where:
                rule, link = where[k]
                self.db.add_traffic(rt.id, hour, usage.key_of(index, link) or 0, rule, link, n)

    def usage(self, rid: int) -> dict:
        now = time.time()
        # 15 days for the charts, and the whole month for a monthly limit (counted from the 1st)
        month = dt.datetime.now().astimezone().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        since = min(now - 15 * usage.DAY, month - usage.DAY)
        traffic = self.db.traffic(rid, since)
        rows = self.db.keys(rid)
        keys = [usage.key_usage(k, self.db.key_usage(k["id"], since), [r for r in traffic if r["key_id"] == k["id"]], now)
                for k in rows]
        # what the last probe found of each key's servers, and the rules that use them now
        index = usage.link_index(rows)
        # the last probe's rows, parsed once per run (hundreds of rows, asked for every minute)
        run = self.db.last_probe_result_id(rid)
        if self._probe_rows.get(rid, ("",))[0] != run:
            full = self.db.last_probe_result(rid) or {}
            self._probe_rows[rid] = (run, {"finished": full.get("finished"),
                                           "rows": [{"link": r.get("link"), "verdict": r.get("verdict")} for r in full.get("rows") or []]})
        st = self._probe_rows[rid][1]
        probe = {k["id"]: {"tested": 0, "good": 0, "flaky": 0, "bad": 0} for k in keys}
        for r in st.get("rows") or []:
            if (kid := usage.key_of(index, r.get("link") or "")) in probe:
                v = r.get("verdict")
                probe[kid]["tested"] += 1
                probe[kid]["good" if v in ("GOOD", "OK") else "flaky" if v == "FLAKY" else "bad"] += 1
        cfg = getattr(self.routers.get(rid), "config", None)
        rules: dict[int, list] = {k["id"]: [] for k in keys}
        if cfg:
            for section, link in podkop.tag_links(cfg["config"]).values():
                kid = usage.key_of(index, link)
                if kid in rules and section not in rules[kid]:
                    rules[kid].append(section)
        for k in keys:
            k["probe"] = dict(probe[k["id"]], finished=st.get("finished") if probe[k["id"]]["tested"] else None)
            k["rules"] = rules[k["id"]]
            if k["kind"] == "link":
                k["servers"] = 1
        return {"now": now, "keys": keys,
                "servers": usage.servers_today(traffic, {k["id"]: k["label"] for k in keys}, now)}

    async def check_usage(self, rt: RouterRuntime) -> None:
        """Act on keys past their threshold once per day, move rules away from
        or back to keys, and refresh the summary for the menu and Overview."""
        u = self.usage(rt.id)
        now = u["now"]
        for k in u["keys"]:
            if usage.over_threshold(k) and not (k["acted_until"] or 0) > now:
                self.db.update_key(k["id"], acted_until=k["next_reset"])
                self._event(rt, "usage_threshold", {"key": k["label"], "pct": k["pct"], "action": k["action"]})
        avoid = sorted(k["id"] for k in self.db.keys(rt.id) if k["action"] == "avoid" and (k["acted_until"] or 0) > now)
        if avoid != (self.db.get_setting(f"avoid:{rt.id}") or []) and now >= rt.move_retry and not rt.moving:
            # one at a time, in the background: it waits until the router took the change
            rt.moving = True
            task = asyncio.create_task(self._move(rt, avoid, [k["label"] for k in u["keys"] if k["id"] in avoid]))
            self.jobs.add(task)
            task.add_done_callback(self.jobs.discard)
        daily = [k for k in u["keys"] if k["daily"] and k["limit"]]
        rt.usage = {"pct": max((k["pct"] for k in daily), default=None),
                    "alerts": [{k_: k[k_] for k_ in ("id", "label", "used", "limit", "pct", "threshold", "action", "forecast")}
                               for k in daily if usage.over_threshold(k) or (k["forecast"] or {}).get("hits_today")]}
        self.publish({"type": "usage", "router_id": rt.id})
        self.publish({"type": "router", "router": rt.snapshot()})

    async def _move(self, rt: RouterRuntime, avoid: list, labels: list) -> None:
        """Remembered once the move went through; a failed one is tried again in 10 minutes."""
        try:
            if await self._move_rules(rt, labels):
                self.db.set_setting(f"avoid:{rt.id}", avoid)
            else:
                rt.move_retry = time.time() + 600
        finally:
            rt.moving = False

    async def _move_rules(self, rt: RouterRuntime, labels: list) -> bool:
        """Rebuild the probe's rules from its last run without the servers of
        the keys moved away from (or with them again, after the reset). Only
        rules that held those servers (or were changed last time) are touched."""
        status = self.db.last_probe_result(rt.id)
        if not status:
            self._event(rt, "usage_move_failed", {"message": "no probe run to take other servers from"})
            return False
        try:
            cur = await self.config(rt.id)
            new = self.probe_config(rt.id, cur, status)
            avoided = self._avoided_links(rt.id)
            touched = set(self.db.get_setting(f"moved:{rt.id}") or []) | {
                sec for sec, link in podkop.tag_links(cur["config"]).values() if usage.key_of(avoided, link)}
            old = podkop.sections_by_name(cur["config"])
            secs = [sec if sec["name"] in touched else old[sec["name"]]
                    for sec in new["sections"] if sec["name"] in old or sec["name"] in touched]
            if all(sec["name"] in old for sec in secs):     # nothing added: keep the rules' order
                order = [sec["name"] for sec in cur["config"]["sections"]]
                secs.sort(key=lambda sec: order.index(sec["name"]))
            new = dict(new, sections=secs)
            if podkop.diff(cur["config"], new):
                note = f"traffic limit of {', '.join(labels)}: rules moved to other keys" if labels else "traffic limit reset"
                vid = (await self.apply(rt.id, cur["fingerprint"], new, note, "usage"))["version"]
                v = await self.wait_version(vid)        # done only when the router took it
                if not v or v["state"] not in OK_JOB_STATES:
                    self._event(rt, "usage_move_failed", {"message": (v or {}).get("message") or "the change did not finish"})
                    return False
            self.db.set_setting(f"moved:{rt.id}", sorted(touched) if avoided else [])
            return True
        except (AgentError, ValueError) as e:
            self._event(rt, "usage_move_failed", {"message": str(e)})
            return False

    async def _scheduler(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self._run_due()
            except Exception:  # noqa: BLE001 - the nightly probes must still start
                log.exception("scheduled changes")
            now = dt.datetime.now()
            try:
                if now.timestamp() - getattr(self, "_flushed", 0) >= 300:
                    self._flushed = now.timestamp()
                    await self.flush_notifications()
            except Exception:  # noqa: BLE001
                log.exception("queued notifications")
            try:
                ns = self.db.get_setting("notify", notify.DEFAULTS)
                today = now.strftime("%Y-%m-%d")
                if ns.get("daily") and notify.configured(ns) and now.hour >= 9 and self.db.get_setting("notify_day") != today:
                    self.db.set_setting("notify_day", today)
                    self._background_task(self.send_notification(ns, self.daily_summary()))
            except Exception:  # noqa: BLE001
                log.exception("daily summary")
            for rid in list(self.routers):
                try:
                    await self._maybe_nightly(rid, now)
                except Exception:  # noqa: BLE001 - one router's trouble must not stop the others
                    log.exception("nightly probe of router %s", rid)

    async def _maybe_nightly(self, rid: int, now: dt.datetime) -> None:
        """Starts the router's nightly probe, and its evening one (1.68: the
        servers are busiest then), within an hour after each time."""
        for field, last in (("schedule", "last_run_day"), ("schedule2", "last_run_day2")):
            await self._maybe_probe_at(rid, now, field, last)

    async def _maybe_probe_at(self, rid: int, now: dt.datetime, field: str, last_field: str) -> None:
        if rid not in self.routers:
            return
        ps = self.db.probe_settings(rid)
        sched = (ps.get(field) or "").strip()
        if not sched:
            return
        try:
            hh, mm = (int(x) for x in sched.split(":"))
        except ValueError:
            return
        # within an hour after the set time, so a manager started at
        # noon doesn't run the nightly probe right away
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now < due:
            due -= dt.timedelta(days=1)     # 23:30's hour goes on after midnight
        day = due.strftime("%Y-%m-%d")
        if ps.get(last_field) == day:
            return
        late = (now - due).total_seconds()
        if late < 3600:
            try:
                await self.start_probe(rid, "schedule")
            except AgentError as e:
                # the router is away, or busy (an apply, a heal probe): try again in 30 s, within the hour
                if e.code in ("unreachable", "timeout", "busy") and late < 3600 - 60:
                    return
                self._event(self.routers[rid], "probe_not_started", {"message": e.message})
            self.db.set_probe_settings(rid, **{last_field: day})
        elif late < 3600 + 120 and not self.routers[rid].online:
            # the hour passed with the router away (not: the manager was started later in the day)
            self._event(self.routers[rid], "probe_not_started", {"message": "the router was away for the hour after its time"})
            self.db.set_probe_settings(rid, **{last_field: day})

    async def _backup_loop(self) -> None:
        """A copy of everything in the data folder once a day (backup.KEEP kept)."""
        told = False        # "backup_failed" was sent: once, until a backup works again
        while True:
            try:
                last = backup.saved(self.key)
                if self.key.exists() and (not last or time.time() - last[0]["t"] >= BACKUP_SECONDS):
                    await asyncio.to_thread(backup.save, self.db, self.key)
                    told = False
            except Exception as e:  # noqa: BLE001 - e.g. a full disk; try again in an hour
                log.exception("daily backup")
                if not told:
                    told = True
                    with contextlib.suppress(Exception):       # (the disk may be too full for the database as well)
                        self._notify(None, "backup_failed", {"message": str(e)})
            await asyncio.sleep(3600)

    async def _pruner(self) -> None:
        while True:
            try:
                self.db.prune(self.db.get_setting("log_days", 14))
            except Exception:  # noqa: BLE001 - e.g. a full disk; try again in an hour
                log.exception("prune")
            await asyncio.sleep(3600)
