"""Connection observations and conservative, reversible recovery decisions.

Log bursts and Kuma notifications are evidence, never votes to evict a server.
Only paired active checks (same targets through direct and proxy paths) may
change eligibility. Identities survive URLTest reordering and display renames.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import time

DEFAULTS = {"enabled": False, "auto_recover": False, "interval": 60,
            "failures": 2, "cooldown": 600, "recovery_successes": 2}


def identity(link: str) -> str:
    from . import podkop       # (podkop imports this module)
    return hashlib.sha256(podkop.bare_link(link).encode()).hexdigest()


def settings(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("unknown reliability setting")
    out = dict(DEFAULTS, **value)
    for k in ("enabled", "auto_recover"):
        if not isinstance(out[k], bool):
            raise ValueError(f"{k} must be true or false")
    for k, lo, hi in (("interval", 30, 300), ("failures", 2, 10),
                      ("cooldown", 60, 3600), ("recovery_successes", 2, 10)):
        if type(out[k]) is not int or not lo <= out[k] <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
    if out["auto_recover"] and not out["enabled"]:
        raise ValueError("enable monitoring before automatic recovery")
    return out


def classify(message: str, code: int = 0) -> str | None:
    s = message.lower()
    if "no such network interface" in s:     # a VPN rule while its tunnel is down (switched off, say): no server's or DNS's fault
        return None
    if "fetch rule-set" in s:        # sing-box could not download a community or remote list: it stays stale
        return "lists"
    # the engine's notes about its settings at each start, and a DNS server that is back
    if re.search(r"dns: (?:server \S+ (?:falls back to provider dns when it fails|answers again)|no provider dns fallback for server"
                 r"|provider dns (?:for the fallback )?on |provider dns, each through)", s):
        return None
    if code in (401, 403, 429) or re.search(r"(?:status code|http[/\d.]*|http status)\s*[:=]?\s*(401|403|429)\b", s):
        return "access"
    if "dns:" in s or "could not resolve" in s or "enotfound" in s:
        return "dns"
    if any(x in s for x in ("timeout", "timed out", "deadline exceeded", "connection reset",
                            "connection refused", "connection lost", "stream aborted", "download stopped",
                            "protocol error", "tls:", "tls error: tls ", "100% packet loss", ": eof")):
        return "transport"
    return None


def log_observation(line: str) -> dict | None:
    kind = classify(line)
    switch = re.search(r"urltest\[([^]]+)\]: switched from outbound (\S+) to (\S+)", line)
    if switch:
        return {"kind": "switch", "scope": switch[1], "message": line[-1000:],
                "previous": switch[2], "server": switch[3]}
    if not kind:
        return None
    tags = re.findall(r"outbound/[^\s\[]+\[([^]]+)\]", line)
    context = re.search(r"\boutbound=([^\s]+)", line)
    dest = re.search(r"\bdestination=([^\s]+)", line)
    if kind == "lists" and (rs := re.search(r"fetch rule-set (\S+?):", line)):
        return {"kind": kind, "scope": rs[1], "destination": "", "message": line[-1000:]}
    return {"kind": kind, "scope": tags[-1] if tags else context[1] if context else "unattributed",
            "destination": dest[1] if dest else "", "message": line[-1000:]}


def selections(config: dict, proxies: dict | None) -> dict:
    groups = {g["name"]: g for g in (proxies or {}).get("groups", [])}
    result = {}
    for s in config.get("sections", []):
        if s.get("options", {}).get("connection_type") != "proxy":
            continue
        tag, seen = s["name"] + "-out", set()
        while tag in groups and tag not in seen:
            seen.add(tag)
            tag = groups[tag].get("now")
        if tag and tag not in groups:
            result[s["name"]] = tag
    return result


def checked_path(rows: list[dict]) -> str:
    """Two independent endpoint successes; access denials are not transport failures."""
    if len({r.get("target") for r in rows}) < 2:
        return "unknown"
    if all(r.get("exit") == 0 and 200 <= r.get("code", 0) < 400 for r in rows):
        return "up"
    if all(r.get("exit") in (5, 6, 7, 18, 28, 35, 52, 55, 56, 60, 92, 97)
           and r.get("code", 0) not in (401, 403, 429) for r in rows):
        return "down"
    return "degraded"


def calm(report: dict) -> bool:
    """Nothing in the check asks for a closer look: every server tested and
    the direct path answered, DNS works, nothing is kept out of its group."""
    nodes = report.get("nodes") or {}
    return (bool(nodes) and all(checked_path(rows) == "up" for rows in nodes.values())
            and checked_path(report.get("direct") or []) == "up"
            and report.get("router_dns") is True and report.get("primary_dns", {}).get("ok") is not False
            and all(payload_state(rows) == "up" for rows in (report.get("payload") or {}).values())
            and not report.get("banned"))


def payload_state(rows: list[dict]) -> str:
    outcome = checked_path(rows)
    if outcome == "up" and not all(v.get("bytes") == 65536 for v in rows):
        return "degraded"
    return outcome


def controls_work(report: dict) -> bool:
    return (checked_path(report.get("direct", [])) == "up" and report.get("router_dns") is True
            and not ((report.get("primary_dns") or {}).get("ok") is False
                     and report.get("provider_dns") is not True))


def advance(previous: dict, report: dict, links: dict, options: dict, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    state = {k: dict(v) for k, v in previous.items()}
    current_tags = {identity(link): tag for tag, link in links.items()}
    for key, item in state.items():
        if key in current_tags:
            item["tag"] = current_tags[key]
    # Unknown DNS, collector failures, a WAN outage or a single blocked test
    # destination must break the consecutive-failure sequence.
    trustworthy = controls_work(report)
    seen = set()
    for tag, rows in report.get("nodes", {}).items():
        if tag not in links:
            continue
        key = identity(links[tag])
        if key in seen:
            continue
        seen.add(key)
        old = state.get(key, {})
        if now - old.get("checked", 0) > max(180, options["interval"] * 3):
            old = dict(old, failures=0, successes=0)
        s = dict(old, tag=tag, checked=now, status=checked_path(rows))
        timings = [v["seconds"] * 1000 for v in rows if v.get("exit") == 0 and isinstance(v.get("seconds"), (int, float))]
        s["response_ms"] = round(sum(timings) / len(timings)) if timings else None
        payload = report.get("payload", {})
        if payload_state(payload.get("diagnostic-direct", [])) == "up":
            body_state = payload_state(payload.get(tag, []))
            if body_state == "down":
                s["status"] = "down"
            s["download_status"] = body_state
        # Once a payload stall is observed, a tiny HEAD-style success cannot
        # clear it. The next check must include a fresh paired payload test.
        elif old.get("download_status") == "down" and s["status"] == "up":
            s["status"] = "unknown"
        s["failures"] = old.get("failures", 0) + 1 if trustworthy and s["status"] == "down" else 0
        s["successes"] = old.get("successes", 0) + 1 if trustworthy and s["status"] == "up" else 0
        recent = [v for v in old.get("recent", []) if now - v[0] < 86400][-119:]
        recent.append([now, int(trustworthy and s["status"] == "down")])
        s.update(recent=recent, samples=len(recent), failed_samples=sum(v[1] for v in recent))
        if s["failures"] >= options["failures"] and not old.get("quarantined"):
            s.update(quarantined=True, until=now + options["cooldown"], reason="repeated paired transport failures")
        if old.get("quarantined") and now >= old.get("until", 0) and s["successes"] >= options["recovery_successes"]:
            s.update(quarantined=False, until=0, reason="cooldown elapsed and recovery checks passed")
        state[key] = s
    # Expire histories of removed nodes and cap persisted state.
    allowed = {identity(v) for v in links.values()}
    return {k: v for k, v in state.items() if k in allowed and now - v.get("checked", 0) < 7 * 86400}


def eligibility(config: dict, links: dict, state: dict, report: dict, now: float) -> list[str]:
    """Exclude only with a freshly verified replacement in the SAME group."""
    if not controls_work(report):
        return []
    banned = []
    for s in config.get("sections", []):
        if s.get("options", {}).get("proxy_config_type") != "urltest":
            continue
        tags = [t for t in links if t.startswith(s["name"] + "-")
                and re.fullmatch(re.escape(s["name"]) + r"-(?:fallback-)?\d+-out", t)]
        healthy = [t for t in tags if state.get(identity(links[t]), {}).get("status") == "up"
                   and not state.get(identity(links[t]), {}).get("quarantined")
                   and now - state.get(identity(links[t]), {}).get("checked", 0) < 120]
        if healthy:
            banned += [t for t in tags if state.get(identity(links[t]), {}).get("quarantined")]
    return sorted(banned)


def rank(row: dict, profile: str) -> tuple:
    def number(k, default):
        try:
            v = float(row.get(k))
            return v if math.isfinite(v) else default
        except (TypeError, ValueError):
            return default
    history = row.get("health") or {}
    # Recent confirmed failures take precedence over short synthetic speed tests.
    penalty = history.get("failed_samples", 0) / max(1, history.get("samples", 0))
    if profile == "streaming":
        return penalty, -number("mbit", 0), number("p90", number("median", 1e9))
    if profile == "interactive":
        return penalty, number("p90", number("median", 1e9)), number("median", 1e9)
    return penalty, number("median", 1e9)


# --- Logs: what went wrong (the problems) ------------------------------------------------------------

ACTIVE = 300                 # s since a problem's last line: it goes on
VPN_START = 60               # s the tunnel may take to come up after it was switched on
VPN_DEV = "pkvpn"            # the interface of the manager's own VPN (VPN page); other VPNs send no events
_VARYING = re.compile(r"""\[\d+ [^\]]+\]|'[^']*'|"[^"]*"|[\w-]+(?:\.[\w-]+)+(?::\d+)?|(?:[0-9a-fA-F]*:){2,}[0-9a-fA-F:]*|\d+""")
_DNS_DOWN = re.compile(r"dns: server (\S+) failed \d+ times in a row|provider DNS does not answer for server (\S+)")


def _vpn_title(events: list[dict], last: float, now: float) -> tuple[str, bool]:
    """What the VPN's events say about failures until last -> (title, is it over)."""
    changes = []
    for e in events:
        d, t = e["data"], e["t"]
        state = {"vpn_down": "lost its connection", "vpn_up": ""}.get(e["type"], "" if d.get("enabled") else "switched off")
        try:       # an event that waited for the manager: the router's own time of it
            t = min(t, dt.datetime.fromisoformat(d.get("agent_time")).timestamp())
        except (TypeError, ValueError):
            pass
        if t <= now:
            changes.append((t, state))
    # (just switched on: the failures before its tunnel is up belong to the time before)
    before = [state for t, state in changes if t + (0 if state else VPN_START) <= last]
    state = before[-1] if before else ""
    over = bool(changes) and not changes[-1][1] and (last < changes[-1][0] + VPN_START or now - last >= ACTIVE)
    if state == "lost its connection":
        return "The VPN lost its connection", over
    return f"The VPN {'was' if over else 'is'} {state or 'not connected'}", over


def log_problems(rows: list[dict], config: dict, events: list[dict], now: float) -> list[dict]:
    """What stored warnings and errors (rows: {t, line, level}) say, as a few
    problems in plain words (Logs): active ones first, then by count. events:
    the router's VPN events, oldest first; now: the end of the time looked at."""
    from . import podkop       # (podkop imports this module)
    rules = {s["name"]: s.get("options") or {} for s in config.get("sections", []) if s.get("type") != "settings"}
    links, names = podkop.tag_links(config), podkop.tag_names(config)
    found: dict[tuple, dict] = {}

    def count(key: tuple, t: float, site: str | None = None, n: int = 1) -> dict:
        x = found.get(key)
        if x is None:
            x = found[key] = {"count": 0, "first": t, "last": t, "names": {}, "hours": {}, "udp": 0}
        x["count"] += n
        x["first"], x["last"] = min(x["first"], t), max(x["last"], t)
        h = int(t // 3600 * 3600)
        x["hours"][h] = x["hours"].get(h, 0) + n
        if site:
            x["names"][site] = x["names"].get(site, 0) + n
        return x

    def site(r: dict | None) -> str | None:
        return r["what"].rpartition(":")[0] or r["what"] if r and r["what"] and r["what"] != "UDP traffic" else None

    for row in rows:
        line, t = row["line"], row["t"]
        p = podkop.parse_log(line)
        r = podkop.log_reason(p)
        if r and r["vpn"]:
            count(("vpn", r["via"]), t, site(r))
        elif m := podkop.DNS_FAILED.search(line):     # (a burst is logged once, with its last name)
            count(("dns_name", m[1]), t, m[4], int(m[2] or 1))
        elif m := _DNS_DOWN.search(line):
            x = count(("dns_server", m[1] or m[2]), t)
            x["silent"] = x.get("silent") or bool(m[2])
        elif (r and (tag := r["tag"]) and tag != "direct-out" and classify(line) == "transport"
              and (rule := links.get(tag, ("",))[0] or podkop.tag_rule(tag) or (tag[:-4] if tag[:-4] in rules else ""))):
            x = count(("server", rule, tag), t, site(r))
            x["udp"] += "listen packet" in line
        elif p["level"] == "error":
            msg = podkop.raw_line(p["msg"])
            # (an open connection breaks off for many reasons, one problem for the reader)
            cut = r is not None and " closed: " in msg
            x = count(("other", p["source"], " closed: " if cut else _VARYING.sub("\0", msg)), t, site(r))
            x["sample"], x["reason"], x["cut"] = msg, r, cut
            if cut:
                x["why"] = x.get("why", {})
                x["why"][r["why"]] = x["why"].get(r["why"], 0) + 1

    out = []
    for (kind, *key), x in found.items():
        rule = tag = server = page = None
        detail, over = "", False
        if kind == "vpn":
            rule = key[0]
            own = rules.get(rule, {}).get("interface", VPN_DEV) == VPN_DEV
            title, over = _vpn_title(events if own else [], x["last"], now)
            detail = f"Sites of rule {rule} {'did' if over else 'do'} not open."
            q, page = f"{rule}-", "vpn" if own else "rules"
        elif kind == "dns_name":
            rule, q = _resolver_rule(key[0]), f"dns: server {key[0]}: "
            title = f"No DNS answer for {next(iter(x['names'])) if len(x['names']) == 1 else str(len(x['names'])) + ' site names'}"
            detail = "A site does not open without a DNS answer." + (f" These are sites of rule {rule}." if rule else "")
            page = "rules" if rule else None
        elif kind == "dns_server":
            rule, q = _resolver_rule(key[0]), f"server {key[0]} "       # (a failed lookup has "server <name>:")
            title = ("The DNS server and the provider's DNS did not answer" if x["silent"]
                     else f"The DNS server{f' of rule {rule}' if rule else ''} did not answer")
            detail = "A site does not open without a DNS answer." if x["silent"] else ""
            page = "rules" if rule else None
        elif kind == "server":
            rule, tag = key
            q = tag
            if rules.get(rule, {}).get("connection_type") == "vpn":
                tag, page, title = None, "vpn", "Connections through the VPN failed"
                detail = f"Some sites of rule {rule} did not open."
            else:
                server, page = names.get(tag), "usage"
                title = f"Connections through server {server or tag} failed"
                users = [rule] + [n for n, o in rules.items() if podkop.same_servers(o) == rule]
                detail = f"Some sites of rule{'s' if len(users) > 1 else ''} {', '.join(users)} did not open."
        else:
            source, text = key
            r = x["reason"] or {}
            q = text.split("\0")         # (one of them, chosen below)
            via = None if x["cut"] else r.get("via")
            rule = links.get(via, ("",))[0] or podkop.tag_rule(via or "") or (via if via in rules else None)
            if x["cut"]:
                why = max(x["why"], key=x["why"].get)
                title = "Open connections were cut" + (f": {why}" if len(x["why"]) == 1 else "")
                detail = f"The most common reason: {why}." if len(x["why"]) > 1 else ""
            elif via:
                title = f"{'Direct connections' if via == 'direct' else f'Connections through {names.get(via, via)}'} failed: {r['why']}"
            else:
                said = re.sub(r"^(?:\[\d+ [^\]]+\]|\W)+", "", x["sample"])
                title = {"sing-box": "", "vpn": "OpenVPN: "}.get(source, f"{source}: " if source else "") + (said if len(said) <= 120 else said[:119] + "…")
            page = "vpn" if source == "vpn" or rule and rules.get(rule, {}).get("connection_type") == "vpn" else "rules" if rule else None
        worst = max(x["hours"].items(), key=lambda h: h[1])
        out.append({"kind": kind, "title": title, "detail": detail, "rule": rule, "tag": tag, "server": server,
                    "count": x["count"], "first": x["first"], "last": x["last"], "active": not over and now - x["last"] < ACTIVE,
                    "names": dict(sorted(x["names"].items(), key=lambda n: -n[1])[:10]),
                    "worst_hour": {"t": worst[0], "count": worst[1]}, "udp": x["udp"], "q": q, "page": page})
    out.sort(key=lambda p: (not p["active"], -p["count"]))
    others = [p for p in out if p["kind"] == "other"][10:]
    out = [p for p in out if p not in others]
    for p in out:
        if p["kind"] == "other":        # the part of its text that the fewest other lines have
            parts = {x[:80].strip() for x in p["q"]} - {""}
            p["q"] = min(sorted(parts), key=lambda x: (sum(x in row["line"] for row in rows), -len(x)), default="")
    return out


def _resolver_rule(server: str) -> str | None:
    """The rule whose own DNS server this is (sing-box's name of it)."""
    return server.removesuffix("-domain-resolver") if server.endswith("-domain-resolver") else None
