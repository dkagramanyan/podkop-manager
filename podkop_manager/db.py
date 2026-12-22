"""SQLite storage: routers, their events and logs, every applied config
version, unapplied drafts, probe settings and runs, keys with their usage and
traffic, saved configs, and the manager's own settings."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from . import routerload
from .podkop import parse_log

SCHEMA = """
CREATE TABLE IF NOT EXISTS routers (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 22,
  host_key TEXT NOT NULL, added REAL NOT NULL, last_event TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_router ON events (router_id, id);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL, line TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '', level TEXT NOT NULL DEFAULT 'info'
);
-- 1.72: by time, not by id: lines the manager missed are stored later (it replaces logs_router)
CREATE INDEX IF NOT EXISTS logs_router_t ON logs (router_id, t);
DROP INDEX IF EXISTS logs_router;
CREATE INDEX IF NOT EXISTS logs_t ON logs (t);
CREATE TABLE IF NOT EXISTS versions (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL, job TEXT, state TEXT NOT NULL,
  message TEXT, note TEXT, fingerprint_before TEXT, config TEXT NOT NULL, diff TEXT NOT NULL,
  details TEXT, trigger TEXT NOT NULL DEFAULT 'web'
);
CREATE INDEX IF NOT EXISTS versions_router ON versions (router_id, id);
CREATE TABLE IF NOT EXISTS probe_settings (
  router_id INTEGER PRIMARY KEY, keys TEXT NOT NULL DEFAULT '[]', options TEXT NOT NULL DEFAULT '[]',
  schedule TEXT NOT NULL DEFAULT '', auto_apply INTEGER NOT NULL DEFAULT 0,
  main_section TEXT NOT NULL DEFAULT 'main', youtube_section TEXT NOT NULL DEFAULT 'youtube',
  last_run_day TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS probe_runs (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, started REAL NOT NULL, finished REAL,
  state TEXT NOT NULL, trigger TEXT NOT NULL, result TEXT, version_id INTEGER
);
CREATE TABLE IF NOT EXISTS drafts (
  router_id INTEGER PRIMARY KEY, config TEXT NOT NULL, base TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_rules (
  router_id INTEGER NOT NULL, section TEXT NOT NULL, countries TEXT NOT NULL DEFAULT '[]',
  protocols TEXT NOT NULL DEFAULT '[]', exit_ips TEXT NOT NULL DEFAULT '[]', name_contains TEXT NOT NULL DEFAULT '',
  top INTEGER NOT NULL DEFAULT 5, fallback INTEGER NOT NULL DEFAULT 2, PRIMARY KEY (router_id, section)
);
CREATE TABLE IF NOT EXISTS keys (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '', limit_source TEXT NOT NULL DEFAULT 'provider', limit_gb REAL NOT NULL DEFAULT 0,
  period TEXT NOT NULL DEFAULT '', reset_time TEXT NOT NULL DEFAULT '00:00', action TEXT NOT NULL DEFAULT 'warn',
  threshold INTEGER NOT NULL DEFAULT 90, acted_until REAL, links TEXT NOT NULL DEFAULT '[]',
  title TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '', UNIQUE (router_id, url)
);
CREATE TABLE IF NOT EXISTS key_usage (
  key_id INTEGER NOT NULL, t REAL NOT NULL, used INTEGER NOT NULL, total INTEGER NOT NULL, expire INTEGER
);
CREATE INDEX IF NOT EXISTS key_usage_key ON key_usage (key_id, t);
CREATE TABLE IF NOT EXISTS traffic (
  router_id INTEGER NOT NULL, hour INTEGER NOT NULL, key_id INTEGER NOT NULL, rule TEXT NOT NULL,
  server TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY (router_id, hour, key_id, rule, server)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS configs (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, t REAL NOT NULL, source TEXT NOT NULL DEFAULT '',
  podkop TEXT NOT NULL DEFAULT '', config TEXT NOT NULL, rules TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS connection_checks (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL, report TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS checks_router ON connection_checks(router_id, id);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, started REAL NOT NULL, last REAL NOT NULL,
  category TEXT NOT NULL, count INTEGER NOT NULL, context TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS incidents_router ON incidents(router_id, id);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, incident_id INTEGER, t REAL NOT NULL,
  source TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS observations_router ON observations(router_id, id);
CREATE INDEX IF NOT EXISTS observations_router_time ON observations(router_id, t);
-- 1.65: the hourly prune and the scheduled changes' check (every 30 s) without whole-table scans
CREATE INDEX IF NOT EXISTS events_t ON events (t);
CREATE INDEX IF NOT EXISTS key_usage_t ON key_usage (t);
CREATE INDEX IF NOT EXISTS traffic_hour ON traffic (hour);
CREATE INDEX IF NOT EXISTS checks_t ON connection_checks (t);
CREATE INDEX IF NOT EXISTS observations_t ON observations (t);
-- 1.67: each time a rule's traffic went to another server
CREATE TABLE IF NOT EXISTS switches (
  id INTEGER PRIMARY KEY, router_id INTEGER NOT NULL, t REAL NOT NULL, rule TEXT NOT NULL,
  from_tag TEXT NOT NULL, to_tag TEXT NOT NULL, kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS switches_router_t ON switches (router_id, t);
-- 1.70: the router's load (routerload.py), one row per sample
CREATE TABLE IF NOT EXISTS load (
  router_id INTEGER NOT NULL, t REAL NOT NULL, seconds REAL NOT NULL, cpu REAL, core REAL, softirq REAL, singbox_cpu REAL,
  load1 REAL, mem_total REAL, mem_used REAL, singbox_mem REAL, wan_down REAL, wan_up REAL, vpn_down REAL, vpn_up REAL,
  connections INTEGER, temp REAL, flash_free REAL, tmp_used REAL, top TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS load_router_t ON load (router_id, t);
CREATE INDEX IF NOT EXISTS load_t ON load (t);
"""

KEY_FIELDS = {"label", "limit_source", "limit_gb", "period", "reset_time", "action", "threshold",
              "acted_until", "links", "title", "why"}

# columns added after the first release: (table, column, declaration)
COLUMNS = [
    ("drafts", "base_config", "TEXT"),       # the router's settings the draft was made on (for a rebase)
    ("logs", "source", "TEXT NOT NULL DEFAULT ''"),
    ("logs", "level", "TEXT NOT NULL DEFAULT 'info'"),
    ("versions", "trigger", "TEXT NOT NULL DEFAULT 'web'"),
    ("probe_runs", "keys", "TEXT NOT NULL DEFAULT '[]'"),
    ("probe_runs", "sections", "TEXT"),                    # a self-heal probe: the rules it is for (JSON list)
    ("probe_runs", "ran_on", "TEXT NOT NULL DEFAULT 'router'"),     # or 'manager'
    ("auto_rules", "max_ping", "INTEGER NOT NULL DEFAULT 700"),
    ("auto_rules", "min_speed", "REAL NOT NULL DEFAULT 40"),
    ("auto_rules", "youtube", "TEXT NOT NULL DEFAULT ''"),
    ("probe_settings", "fix_fingerprint", "INTEGER NOT NULL DEFAULT 0"),
    ("probe_settings", "test_from", "TEXT NOT NULL DEFAULT 'router'"),
    ("auto_rules", "keys", "TEXT NOT NULL DEFAULT '[]'"),
    ("auto_rules", "profile", "TEXT NOT NULL DEFAULT 'balanced'"),
    ("auto_rules", "heal_fallback", "TEXT NOT NULL DEFAULT ''"),     # 1.40.0: self-heal's wider countries
    ("auto_rules", "unlock", "TEXT NOT NULL DEFAULT '[]'"),          # 1.54.0: services the probe asks through each server
    ("versions", "due", "REAL"),                 # a change scheduled for this time
    ("configs", "router", "TEXT NOT NULL DEFAULT '{}'"),             # 1.58.0: kill switch, Protected, self-heal off, probe
    ("versions", "base_config", "TEXT"),         # ... and the router's settings it was made on
    ("probe_settings", "schedule2", "TEXT NOT NULL DEFAULT ''"),      # 1.68.0: a second run, in the evening
    ("probe_settings", "last_run_day2", "TEXT NOT NULL DEFAULT ''"),
]


class DB:
    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            # every statement is its own commit (a log line, a traffic row): with FULL each one
            # waits for the disk. NORMAL in WAL mode cannot corrupt the database; a power cut
            # may lose the last moments' rows.
            self.conn.execute("PRAGMA synchronous=NORMAL")
        self.migrate()

    def migrate(self) -> None:
        """Tables and columns of this version, also for a restored backup."""
        with self.lock:
            self.conn.executescript(SCHEMA)
            # zapret (1.55-1.61) is gone: its settings with it (configs.zapret of an older database stays unused)
            self.conn.execute("DELETE FROM settings WHERE key LIKE 'zapret%'")
            added = set()
            for table, col, decl in COLUMNS:
                if col not in [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                    added.add((table, col))
            # (after the columns: "due" is one of them)
            self.conn.execute("CREATE INDEX IF NOT EXISTS versions_scheduled ON versions (state, due)")
            if ("logs", "source") in added:
                rows = self.conn.execute("SELECT id, line FROM logs").fetchall()
                parsed = [(p["source"], p["level"], r[0]) for r in rows for p in [parse_log(r[1])]]
                self.conn.executemany("UPDATE logs SET source = ?, level = ? WHERE id = ?", parsed)
        # lines stored before they counted as noise: only the lines added since the last
        # start are read (it was every line of 14 days at every start)
        upto = (self.one("SELECT max(id) AS n FROM logs") or {}).get("n") or 0
        noise = [(r["id"],) for r in self.q("SELECT id, line FROM logs WHERE id > ? AND level != 'noise' AND line LIKE '%arpa% IN PTR%'",
                                            self.get_setting("logs_noise_upto") or 0)
                 if parse_log(r["line"])["level"] == "noise"]
        if noise:
            with self.lock:
                self.conn.executemany("UPDATE logs SET level = 'noise' WHERE id = ?", noise)
        self.set_setting("logs_noise_upto", upto)
        # 1.72: the errors of a VPN rule whose tunnel is down are no noise any more (each line once: after the
        # first time only those added since the last start, which are noise if 1.71 ran meanwhile)
        shown = [(p["level"], r["id"]) for r in self.q("SELECT id, line FROM logs WHERE id > ? AND level = 'noise' AND line LIKE '%no such network interface%'",
                                                       self.get_setting("logs_vpn_upto") or 0)
                 if (p := parse_log(r["line"]))["level"] != "noise"]
        self.many("UPDATE logs SET level = ? WHERE id = ?", shown)
        self.set_setting("logs_vpn_upto", upto)
        # 1.28.0 kept a rule's keys with its probe parameters
        for r in self.q("SELECT router_id, section, keys FROM auto_rules WHERE keys != '[]'"):
            if r["section"] not in self.rule_keys(r["router_id"]):
                self.set_rule_keys(r["router_id"], r["section"], json.loads(r["keys"]))
        self.x("UPDATE auto_rules SET keys = '[]' WHERE keys != '[]'")

    def q(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def x(self, sql: str, *args) -> int:
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    def many(self, sql: str, rows: list) -> None:
        """One statement for many rows, in one transaction."""
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    # --- settings ---------------------------------------------------------------
    def get_setting(self, key: str, default=None):
        r = self.one("SELECT value FROM settings WHERE key = ?", key)
        return json.loads(r["value"]) if r else default

    def set_setting(self, key: str, value) -> None:
        self.x("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
               key, json.dumps(value))

    # --- routers ----------------------------------------------------------------
    def routers(self) -> list[dict]:
        return self.q("SELECT * FROM routers ORDER BY id")

    def router(self, rid: int) -> dict | None:
        return self.one("SELECT * FROM routers WHERE id = ?", rid)

    def add_router(self, name: str, host: str, port: int, host_key: str) -> int:
        rid = self.x("INSERT INTO routers (name, host, port, host_key, added) VALUES (?, ?, ?, ?, ?)",
                     name, host, port, host_key, time.time())
        self.x("INSERT OR IGNORE INTO probe_settings (router_id) VALUES (?)", rid)
        return rid

    def update_router(self, rid: int, **fields) -> None:
        for k, v in fields.items():
            assert k in {"name", "host", "port", "host_key", "last_event"}
            self.x(f"UPDATE routers SET {k} = ? WHERE id = ?", v, rid)

    def delete_router(self, rid: int) -> None:
        with self.lock:
            self.conn.execute("BEGIN")
        try:
            self._delete_router(rid)
        except BaseException:
            with self.lock:
                self.conn.execute("ROLLBACK")
            raise
        with self.lock:
            self.conn.execute("COMMIT")

    def _delete_router(self, rid: int) -> None:
        self.x("DELETE FROM key_usage WHERE key_id IN (SELECT id FROM keys WHERE router_id = ?)", rid)
        for table in ("events", "logs", "versions", "probe_runs", "drafts", "auto_rules", "keys", "traffic",
                      "connection_checks", "incidents", "observations", "switches", "load"):
            self.x(f"DELETE FROM {table} WHERE router_id = ?", rid)
        self.x("DELETE FROM probe_settings WHERE router_id = ?", rid)
        # the hub's per-router settings, so a router that gets this id later starts clean
        for name in ("traffic", "avoid", "moved", "lists_to_rules", "countries_to_rules", "rules_base", "imported",
                     "rule_keys", "rule_keys_base", "rule_links", "rule_links_base", "keys_synced",
                     "reliability", "server_health", "kuma_token", "heal_probe", "entry_ips",
                     "router_pending", "pending_version", "last_undone", "watch", "hold", "bad_servers", "lists_copy", "auto_restart_at", "load"):
            self.x("DELETE FROM settings WHERE key = ?", f"{name}:{rid}")
        self.x("DELETE FROM routers WHERE id = ?", rid)

    # --- events and logs ----------------------------------------------------------
    def add_event(self, rid: int, etype: str, data: dict, t: float | None = None) -> int:
        return self.x("INSERT INTO events (router_id, t, type, data) VALUES (?, ?, ?, ?)",
                      rid, t or time.time(), etype, json.dumps(data))

    def events(self, rid: int, limit: int = 100) -> list[dict]:
        rows = self.q("SELECT * FROM events WHERE router_id = ? ORDER BY id DESC LIMIT ?", rid, limit)
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def add_log(self, rid: int, line: str, source: str = "", level: str = "info") -> None:
        self.x("INSERT INTO logs (router_id, t, line, source, level) VALUES (?, ?, ?, ?, ?)",
               rid, time.time(), line, source, level)

    def add_logs(self, rid: int, rows: list[tuple]) -> None:
        """Lines written earlier: (t, line, source, level) each."""
        self.many("INSERT INTO logs (router_id, t, line, source, level) VALUES (?, ?, ?, ?, ?)", [(rid, *r) for r in rows])

    def add_switch(self, rid: int, rule: str, from_tag: str, to_tag: str, kind: str, t: float | None = None) -> None:
        """kind: urltest (podkop's own choice moved) or moved (the manager moved the rule)."""
        self.x("INSERT INTO switches (router_id, t, rule, from_tag, to_tag, kind) VALUES (?, ?, ?, ?, ?, ?)",
               rid, time.time() if t is None else t, rule, from_tag, to_tag, kind)

    def switch_counts(self, rid: int, since: float) -> dict:
        """rule -> switches since then."""
        return {r["rule"]: r["n"] for r in self.q(
            "SELECT rule, count(*) AS n FROM switches WHERE router_id = ? AND t >= ? GROUP BY rule", rid, since)}

    def logs(self, rid: int, q: str = "", limit: int = 500, sources: list[str] | None = None,
             levels: list[str] | None = None, since: float | None = None, until: float | None = None,
             first: bool = False) -> list[dict]:
        """Oldest first: the newest `limit` lines, or with first the oldest (from since on)."""
        sql, args = "SELECT * FROM logs WHERE router_id = ?", [rid]
        if since is not None:
            sql += " AND t >= ?"
            args.append(since)
        if until is not None:
            sql += " AND t <= ?"
            args.append(until)
        if q:
            sql += " AND line LIKE ?"
            args.append(f"%{q}%")
        for col, values in (("source", sources), ("level", levels)):
            if values:
                sql += f" AND {col} IN ({', '.join('?' * len(values))})"
                args += values
        if first:
            return self.q(sql + " ORDER BY t, id LIMIT ?", *args, limit)
        rows = self.q(sql + " ORDER BY t DESC, id DESC LIMIT ?", *args, limit)
        return rows[::-1]

    def prune(self, log_days: int = 14, event_days: int = 180, versions: int = 500, probe_results: int = 30) -> None:
        now = time.time()
        self.x("DELETE FROM logs WHERE t < ?", now - log_days * 86400)
        self.x("DELETE FROM events WHERE t < ?", now - event_days * 86400)
        self.x("DELETE FROM key_usage WHERE t < ?", now - 60 * 86400)
        self.x("DELETE FROM traffic WHERE hour < ?", now - 60 * 86400)
        self.x("DELETE FROM observations WHERE t < ?", now - log_days * 86400)       # (they quote the log's lines)
        for table in ("connection_checks", "switches"):
            self.x(f"DELETE FROM {table} WHERE t < ?", now - 14 * 86400)
        self.x("DELETE FROM incidents WHERE last < ?", now - 14 * 86400)
        self.x("DELETE FROM load WHERE t < ?", now - routerload.KEEP_DAYS * 86400)
        # each version holds a whole config and each probe run all its rows: keep the newest
        self.x("DELETE FROM versions WHERE state != 'scheduled' AND id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER "
               "(PARTITION BY router_id ORDER BY id DESC) AS n FROM versions) WHERE n > ?)", versions)
        # (counted among runs that still have a result; the newest full run's stays, however many heal runs came after)
        self.x("UPDATE probe_runs SET result = NULL WHERE result IS NOT NULL AND id IN (SELECT id FROM (SELECT id, "
               "ROW_NUMBER() OVER (PARTITION BY router_id ORDER BY id DESC) AS n FROM probe_runs WHERE result IS NOT NULL) WHERE n > ?) "
               "AND id NOT IN (SELECT max(id) FROM probe_runs WHERE result IS NOT NULL AND trigger != 'heal' GROUP BY router_id)",
               probe_results)

    # --- the router's load -------------------------------------------------------------
    def add_load(self, rid: int, t: float, row: dict) -> None:
        cols = [*routerload.COLUMNS, "top"]
        self.x(f"INSERT INTO load (router_id, t, {', '.join(cols)}) VALUES (?, ?{', ?' * len(cols)})", rid, t, *(row[c] for c in cols))

    def load_rows(self, rid: int, since: float) -> list[dict]:
        return self.q("SELECT * FROM load WHERE router_id = ? AND t >= ? ORDER BY t", rid, since)

    def load_points(self, rid: int, since: float, step: int) -> list[dict]:
        """The highest value of each column in every step seconds."""
        cols = ", ".join(f"max({c}) AS {c}" for c in routerload.COLUMNS if c != "seconds")
        return self.q(f"SELECT CAST(t / ? AS INTEGER) * ? AS t, {cols} FROM load WHERE router_id = ? AND t >= ? GROUP BY 1 ORDER BY 1",
                      step, step, rid, since)

    def load_summary(self, rid: int, since: float) -> dict:
        """Averages, highest values, how long the CPU was full, and the samples with the busiest CPU and the newest."""
        cols = [c for c in routerload.COLUMNS if c != "seconds"]
        r = self.one(f"SELECT count(*) AS n, sum(seconds) AS seconds, sum(CASE WHEN cpu >= ? OR core >= ? THEN seconds ELSE 0 END) AS full_s, "
                     + ", ".join(f"avg({c}) AS avg_{c}, max({c}) AS max_{c}" for c in cols)
                     + " FROM load WHERE router_id = ? AND t >= ?", routerload.FULL_CPU, routerload.FULL_CORE, rid, since)
        pick = "SELECT * FROM load WHERE router_id = ? AND t >= ? ORDER BY {} DESC LIMIT 1"
        rows = [self.one(pick.format(o), rid, since) for o in ("cpu", "t")]
        for x in rows:
            if x:
                x["top"] = json.loads(x["top"])
        return {"samples": r["n"], "seconds": r["seconds"] or 0, "full": r["full_s"] or 0, "busiest": rows[0], "last": rows[1],
                "avg": {c: r[f"avg_{c}"] for c in cols}, "max": {c: r[f"max_{c}"] for c in cols}}

    # --- config versions ------------------------------------------------------------
    def observe(self, rid: int, source: str, data: dict, context: dict, now: float | None = None) -> int | None:
        now = time.time() if now is None else now
        category = "network" if data["kind"] in ("transport", "dns") else data["kind"] + ":" + data.get("scope", "")
        with self.lock:
            row = self.conn.execute("SELECT id, last FROM incidents WHERE router_id = ? AND category = ? "
                                    "ORDER BY id DESC LIMIT 1", (rid, category)).fetchone()
            iid = None
            if data["kind"] not in ("switch", "recovery", "pending", "test"):
                if row and now - row["last"] <= 30:
                    iid = row["id"]
                    self.conn.execute("UPDATE incidents SET last = ?, count = count + 1 WHERE id = ?", (now, iid))
                else:
                    iid = self.conn.execute("INSERT INTO incidents(router_id, started, last, category, count, context) "
                                            "VALUES (?, ?, ?, ?, 1, ?)",
                                            (rid, now, now, category, json.dumps(context() if callable(context) else context))).lastrowid
            self.conn.execute("INSERT INTO observations(router_id, incident_id, t, source, data) VALUES (?, ?, ?, ?, ?)",
                              (rid, iid, now, source, json.dumps(data)))
        return iid

    def observation_summary(self, rid: int, since: float, until: float) -> dict:
        """Count the full window, independently of the recent-evidence display limit."""
        groups = self.q("""
            SELECT source, json_extract(data, '$.kind') AS kind,
                   coalesce(json_extract(data, '$.scope'), '') AS scope,
                   count(*) AS count, min(t) AS first, max(t) AS last, max(id) AS latest_id
            FROM observations WHERE router_id = ? AND t >= ? AND t <= ?
            GROUP BY source, kind, scope ORDER BY count DESC, last DESC
        """, rid, since, until)
        total = sum(g["count"] for g in groups)
        failures = sum(g["count"] for g in groups if g["kind"] not in ("switch", "recovery", "pending", "test"))
        shown = groups[:100]
        if shown:
            ids = [g["latest_id"] for g in shown]
            samples = {r["id"]: json.loads(r["data"]) for r in self.q(
                f"SELECT id, data FROM observations WHERE id IN ({','.join('?' for _ in ids)})", *ids)}
            for group in shown:
                group["sample"] = samples[group.pop("latest_id")]
        return {"since": since, "until": until, "total": total, "failures": failures,
                "group_count": len(groups), "groups": shown}

    def connection_history(self, rid: int, since: float = 0) -> dict:
        checks = self.q("SELECT * FROM connection_checks WHERE router_id = ? ORDER BY id DESC LIMIT 60", rid)
        incidents = self.q("SELECT * FROM incidents WHERE router_id = ? AND last >= ? ORDER BY id DESC LIMIT 100", rid, since)
        observations = self.q("SELECT * FROM observations WHERE router_id = ? AND t >= ? ORDER BY id DESC LIMIT 300", rid, since)
        for rows, key in ((checks, "report"), (incidents, "context"), (observations, "data")):
            for row in rows:
                row[key] = json.loads(row[key])
        return {"checks": checks, "incidents": incidents, "observations": observations}

    def add_version(self, rid: int, config: dict, diff: list, note: str, base: str, trigger: str = "web",
                    due: float | None = None, base_config: dict | None = None) -> int:
        """A change being applied now, or (due) one scheduled for later, with the settings it was made on."""
        return self.x("INSERT INTO versions (router_id, t, state, note, fingerprint_before, config, diff, trigger, due, "
                      "base_config) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      rid, time.time(), "scheduled" if due else "pending", note, base, json.dumps(config),
                      json.dumps(diff), trigger, due, json.dumps(base_config) if base_config is not None else None)

    def update_version(self, vid: int, **fields) -> None:
        for k, v in fields.items():
            assert k in {"job", "state", "message", "details", "config", "diff", "t", "fingerprint_before"}
            self.x(f"UPDATE versions SET {k} = ? WHERE id = ?",
                   json.dumps(v) if k in ("details", "config", "diff") else v, vid)

    def scheduled(self, rid: int | None = None) -> list[dict]:
        """Changes waiting for their time (of one router, or all), soonest first."""
        rows = self.q("SELECT id, router_id, due, note, diff FROM versions WHERE state = 'scheduled' "
                      + ("AND router_id = ? " if rid is not None else "") + "ORDER BY due, id",
                      *(() if rid is None else (rid,)))
        for r in rows:
            r["changes"] = len(json.loads(r.pop("diff")))
        return rows

    def versions(self, rid: int, limit: int = 100, before: int | None = None) -> list[dict]:
        """Newest first, with from the job's answer: the fingerprint the router
        had after it, how long it took, and why it was undone or rejected."""
        rows = self.q("SELECT id, router_id, t, job, state, message, note, diff, details, trigger, due FROM versions "
                      "WHERE router_id = ? AND id < ? ORDER BY id DESC LIMIT ?", rid, before or 2**62, limit)
        for r in rows:
            r["diff"] = json.loads(r["diff"])
            d = json.loads(r.pop("details") or "null") or {}
            r["fingerprint_after"] = d.get("fingerprint_after")
            r["reason"] = d.get("reason")
            r["problems"] = d.get("problems")
            r["code"] = d.get("code")
            r["seconds"] = _seconds(d.get("started"), d.get("finished"))
        return rows

    def version_state(self, vid: int) -> str | None:
        """Only the state: the ones that ask every few seconds do not parse two configs each time."""
        r = self.one("SELECT state FROM versions WHERE id = ?", vid)
        return r["state"] if r else None

    def version(self, vid: int, brief: bool = False) -> dict | None:
        """brief: without the configs and the diff (the apply dialog's state)."""
        if brief:
            r = self.one("SELECT * FROM versions WHERE id = ?", vid)
            if r:
                for k in ("config", "base_config", "diff"):
                    r.pop(k, None)
                r["details"] = json.loads(r["details"]) if r["details"] else None
            return r
        r = self.one("SELECT * FROM versions WHERE id = ?", vid)
        if r:
            for k in ("config", "diff", "details", "base_config"):
                r[k] = json.loads(r[k]) if r[k] else None
        return r

    # --- probe ------------------------------------------------------------------------
    def probe_settings(self, rid: int) -> dict:
        r = self.one("SELECT * FROM probe_settings WHERE router_id = ?", rid) or {}
        for k in ("keys", "options"):
            r[k] = json.loads(r.get(k) or "[]")
        return r

    def set_probe_settings(self, rid: int, **fields) -> None:
        self.x("INSERT OR IGNORE INTO probe_settings (router_id) VALUES (?)", rid)
        for k, v in fields.items():
            assert k in {"keys", "options", "schedule", "auto_apply", "main_section", "youtube_section",
                         "last_run_day", "fix_fingerprint", "test_from", "schedule2", "last_run_day2"}
            self.x(f"UPDATE probe_settings SET {k} = ? WHERE router_id = ?",
                   json.dumps(v) if k in ("keys", "options") else v, rid)

    def add_probe_run(self, rid: int, trigger: str, keys: list | None = None, sections: list | None = None,
                      ran_on: str = "router") -> int:
        return self.x("INSERT INTO probe_runs (router_id, started, state, trigger, keys, sections, ran_on) "
                      "VALUES (?, ?, 'running', ?, ?, ?, ?)", rid, time.time(), trigger, json.dumps(keys or []),
                      json.dumps(sections) if sections is not None else None, ran_on)

    def last_probe_keys(self, rid: int) -> list:
        """The keys the newest run was started with."""
        r = self.one("SELECT keys FROM probe_runs WHERE router_id = ? ORDER BY id DESC LIMIT 1", rid)
        return json.loads(r["keys"]) if r else []

    def finish_probe_run(self, run_id: int, state: str, result: dict | None, version_id: int | None = None):
        self.x("UPDATE probe_runs SET finished = ?, state = ?, result = ?, version_id = ? WHERE id = ?",
               time.time(), state, json.dumps(result) if result is not None else None, version_id, run_id)

    def probe_runs(self, rid: int, limit: int = 20) -> list[dict]:
        rows = self.q("SELECT p.id, p.started, p.finished, p.state, p.trigger, p.version_id, v.state AS version_state "
                      "FROM probe_runs p LEFT JOIN versions v ON v.id = p.version_id "
                      "WHERE p.router_id = ? ORDER BY p.id DESC LIMIT ?", rid, limit)
        return rows

    def probe_result(self, run_id: int) -> dict | None:
        r = self.one("SELECT result FROM probe_runs WHERE id = ?", run_id)
        return json.loads(r["result"]) if r and r["result"] else None

    def last_probe_result(self, rid: int) -> dict | None:
        """probe-status of the newest finished full run (a self-heal probe
        tests only its rules' countries, so it is not one)."""
        r = self.one("SELECT result FROM probe_runs WHERE router_id = ? AND state = 'done' AND result IS NOT NULL "
                     "AND trigger != 'heal' ORDER BY id DESC LIMIT 1", rid)
        return json.loads(r["result"]) if r else None

    def last_probe_result_id(self, rid: int) -> int | None:
        r = self.one("SELECT id FROM probe_runs WHERE router_id = ? AND state = 'done' AND result IS NOT NULL "
                     "AND trigger != 'heal' ORDER BY id DESC LIMIT 1", rid)
        return r["id"] if r else None

    def last_probe_finished(self, rid: int) -> float:
        """When the newest successful full run ended (0: never)."""
        r = self.one("SELECT finished FROM probe_runs WHERE router_id = ? AND state = 'done' AND result IS NOT NULL "
                     "AND trigger != 'heal' ORDER BY id DESC LIMIT 1", rid)
        return (r or {}).get("finished") or 0

    def applied_configs(self, rid: int, limit: int = 50) -> list[dict]:
        """The configs of the router's applied versions, newest first."""
        return [json.loads(r["config"]) for r in self.q(
            "SELECT config FROM versions WHERE router_id = ? AND state = 'applied' AND config IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", rid, limit)]

    def config_changes(self, rid: int, since: float) -> list[tuple]:
        """(when it was done, config) of the router's applied versions, oldest first, from the last one before since on."""
        rows = self.q("SELECT t, config, details FROM versions WHERE router_id = ? AND state = 'applied' AND t >= coalesce("
                      "(SELECT max(t) FROM versions WHERE router_id = ? AND state = 'applied' AND t < ?), 0) ORDER BY t, id", rid, rid, since)
        out = []
        for r in rows:
            d = json.loads(r["details"] or "null") or {}
            out.append((r["t"] + (_seconds(d.get("started"), d.get("finished")) or 0), json.loads(r["config"])))
        return out

    # --- keys: subscriptions (the probe's keys) and single links, with usage ---------------
    def keys(self, rid: int) -> list[dict]:
        rows = self.q("SELECT * FROM keys WHERE router_id = ? ORDER BY kind DESC, id", rid)
        for r in rows:
            r["links"] = json.loads(r["links"])
        return rows

    def key(self, kid: int) -> dict | None:
        r = self.one("SELECT * FROM keys WHERE id = ?", kid)
        if r:
            r["links"] = json.loads(r["links"])
        return r

    def sync_sub_keys(self, rid: int, urls: list) -> None:
        """One key row per subscription of the probe; removed ones go."""
        for u in urls:
            self.x("INSERT OR IGNORE INTO keys (router_id, kind, url) VALUES (?, 'sub', ?)", rid, u)
        for r in self.q("SELECT id, url FROM keys WHERE router_id = ? AND kind = 'sub'", rid):
            if r["url"] not in urls:
                self.delete_key(r["id"])

    def add_link_key(self, rid: int, url: str, label: str, limit_gb: float) -> int:
        return self.x("INSERT INTO keys (router_id, kind, url, label, limit_source, limit_gb) "
                      "VALUES (?, 'link', ?, ?, 'manual', ?)", rid, url, label, limit_gb)

    def update_key(self, kid: int, **fields) -> None:
        for k, v in fields.items():
            assert k in KEY_FIELDS
            self.x(f"UPDATE keys SET {k} = ? WHERE id = ?", json.dumps(v) if k == "links" else v, kid)

    def delete_key(self, kid: int) -> None:
        self.x("DELETE FROM key_usage WHERE key_id = ?", kid)
        self.x("DELETE FROM traffic WHERE key_id = ?", kid)
        self.x("DELETE FROM keys WHERE id = ?", kid)

    def add_key_usage(self, kid: int, t: float, used: int, total: int, expire: int | None) -> None:
        self.x("INSERT INTO key_usage (key_id, t, used, total, expire) VALUES (?, ?, ?, ?, ?)",
               kid, t, used, total, expire)

    def key_usage(self, kid: int, since: float) -> list[dict]:
        return self.q("SELECT t, used, total, expire FROM key_usage WHERE key_id = ? AND t >= ? ORDER BY t",
                      kid, since)

    def add_traffic(self, rid: int, hour: int, key_id: int, rule: str, server: str, nbytes: int) -> None:
        self.x("INSERT INTO traffic (router_id, hour, key_id, rule, server, bytes) VALUES (?, ?, ?, ?, ?, ?) "
               "ON CONFLICT (router_id, hour, key_id, rule, server) DO UPDATE SET bytes = bytes + excluded.bytes",
               rid, hour, key_id, rule, server, nbytes)

    def traffic(self, rid: int, since: float) -> list[dict]:
        return self.q("SELECT hour, key_id, rule, server, bytes FROM traffic WHERE router_id = ? AND hour >= ?",
                      rid, since)

    # --- drafts: unapplied changes, one per router ----------------------------------------
    def draft(self, rid: int) -> dict | None:
        r = self.one("SELECT config, base, updated, base_config FROM drafts WHERE router_id = ?", rid)
        if r:
            r["config"] = json.loads(r["config"])
            r["base_config"] = json.loads(r["base_config"]) if r["base_config"] else None
        return r

    def set_draft(self, rid: int, config: dict, base: str, base_config: dict | None = None) -> None:
        """base_config: the router's settings with fingerprint base; left out, the
        draft keeps the one it had while its base stays the same."""
        self.x("INSERT INTO drafts (router_id, config, base, updated, base_config) VALUES (?, ?, ?, ?, ?) "
               "ON CONFLICT (router_id) DO UPDATE SET config = excluded.config, base = excluded.base, "
               "updated = excluded.updated, base_config = CASE WHEN excluded.base_config IS NULL AND "
               "drafts.base = excluded.base THEN drafts.base_config ELSE excluded.base_config END",
               rid, json.dumps(config), base, time.time(), json.dumps(base_config) if base_config is not None else None)

    def delete_draft(self, rid: int) -> None:
        self.x("DELETE FROM drafts WHERE router_id = ?", rid)

    # --- rules whose servers the probe picks by country ---------------------------------
    def auto_rules(self, rid: int) -> list[dict]:
        rows = self.q("SELECT * FROM auto_rules WHERE router_id = ? ORDER BY section", rid)
        for r in rows:
            for k in ("countries", "protocols", "exit_ips", "unlock"):
                r[k] = json.loads(r[k])
            r.pop("keys")                     # 1.28.0's, now in rule_keys
            if r["youtube"] == "ru":          # before 0.9.0: "sees Russia"
                r["youtube"] = "RU"
        return rows

    def auto_rule(self, rid: int, section: str) -> dict | None:
        return next((r for r in self.auto_rules(rid) if r["section"] == section), None)

    def set_auto_rule(self, rid: int, section: str, rule: dict) -> None:
        self.x("INSERT INTO auto_rules (router_id, section, countries, protocols, exit_ips, name_contains, top, fallback, "
               "max_ping, min_speed, youtube, profile, heal_fallback, unlock) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (router_id, section) "
               "DO UPDATE SET countries = excluded.countries, protocols = excluded.protocols, exit_ips = excluded.exit_ips, "
               "name_contains = excluded.name_contains, top = excluded.top, fallback = excluded.fallback, "
               "max_ping = excluded.max_ping, min_speed = excluded.min_speed, youtube = excluded.youtube, profile = excluded.profile, "
               "heal_fallback = excluded.heal_fallback, unlock = excluded.unlock",
               rid, section, json.dumps(rule["countries"]), json.dumps(rule["protocols"]), json.dumps(rule["exit_ips"]),
               rule["name_contains"], rule["top"], rule["fallback"], rule["max_ping"], rule["min_speed"], rule["youtube"],
               rule.get("profile", "balanced"), rule.get("heal_fallback", ""), json.dumps(rule.get("unlock") or []))

    def delete_auto_rule(self, rid: int, section: str) -> None:
        self.x("DELETE FROM auto_rules WHERE router_id = ? AND section = ?", rid, section)

    # --- the keys whose servers a URLTest rule takes: {section: [key ids]} ------------------
    def rule_keys(self, rid: int) -> dict:
        return self.get_setting(f"rule_keys:{rid}") or {}

    def set_rule_keys(self, rid: int, section: str, ids: list) -> None:
        rk = self.rule_keys(rid)
        if ids:
            rk[section] = sorted(set(ids))
        else:
            rk.pop(section, None)
        self.set_setting(f"rule_keys:{rid}", rk)

    # --- your own servers a rule with keys takes too: {section: [links]} ----------------------
    def rule_links(self, rid: int) -> dict:
        return self.get_setting(f"rule_links:{rid}") or {}

    def set_rule_links(self, rid: int, section: str, links: list) -> None:
        rl = self.rule_links(rid)
        if links:
            rl[section] = links
        else:
            rl.pop(section, None)
        self.set_setting(f"rule_links:{rid}", rl)

    # --- saved configs (not tied to a router) ------------------------------------
    def configs(self) -> list[dict]:
        rows = self.q("SELECT * FROM configs ORDER BY id DESC")
        for r in rows:
            r["config"], r["rules"] = json.loads(r["config"]), json.loads(r["rules"])
            r.pop("zapret", None)
            r["router"] = json.loads(r.get("router") or "{}")
        return rows

    def saved_config(self, cid: int) -> dict | None:
        return next((r for r in self.configs() if r["id"] == cid), None)

    def add_config(self, name: str, config: dict, rules: dict, source: str, podkop: str = "",
                   router: dict | None = None) -> int:
        return self.x("INSERT INTO configs (name, t, source, podkop, config, rules, router) VALUES (?, ?, ?, ?, ?, ?, ?)",
                      name, time.time(), source, podkop, json.dumps(config), json.dumps(rules), json.dumps(router or {}))

    def rename_config(self, cid: int, name: str) -> None:
        self.x("UPDATE configs SET name = ? WHERE id = ?", name, cid)

    def delete_config(self, cid: int) -> None:
        self.x("DELETE FROM configs WHERE id = ?", cid)

    def copy_to(self, path: Path) -> None:
        """A consistent copy of the whole database, for a backup."""
        # through a connection of its own: with the shared one (and its lock) every request
        # and every log line would wait until the copy is done
        src, dst = sqlite3.connect(str(self.path)), sqlite3.connect(str(path))
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

    def restore_from(self, path: Path) -> None:
        """Replaces everything with the database at path (a backup)."""
        src = sqlite3.connect(str(path))
        try:
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not {"routers", "versions", "settings"} <= tables:
                raise ValueError("the backup's database is not podkop-manager's")
            with self.lock:
                src.backup(self.conn)
        except sqlite3.DatabaseError as e:
            raise ValueError(f"the backup's database is damaged: {e}") from None
        finally:
            src.close()
        self.migrate()


def _seconds(start: str | None, end: str | None) -> int | None:
    """Seconds between two of the agent's UTC times (2026-10-17T21:03:05Z)."""
    try:
        f = "%Y-%m-%dT%H:%M:%SZ"
        return int((datetime.strptime(end, f) - datetime.strptime(start, f)).total_seconds())
    except (TypeError, ValueError):
        return None
