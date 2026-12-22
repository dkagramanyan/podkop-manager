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
# what differs between two lines of one failure: ids, quoted texts, names, addresses, numbers (not those of a
# rule or a server: 'main', vpn_1, main-2-out)
_VARYING = re.compile(r"""\[\d+ [^\]]+\]|(?<!\w)(['"])(?!\w+\1).*?\1(?!\w)|[\w-]+(?:\.[\w-]+)+(?::\d+)?|(?:[0-9a-fA-F]*:){2,}[0-9a-fA-F:]*|(?<![\w-])\d\w*""")
_DIALED = re.compile(r"^(?:dial UDP connection: |(?:dial|read|write) (?:tcp|udp)\d? \S+: |(?:connect|read|write): |lookup \S+: )+")
# a known reason of podkop.log_reason, said of sites and of a server
_FAILS = {"no answer in time": ("do not answer", "does not answer"),
          "the connection was refused": ("refuse the connection", "refuses the connection"),
          "the connection was reset": ("break off the connection", "breaks off the connection"),
          "the connection was closed": ("close the connection", "closes the connection"),
          "the network could not be reached": ("cannot be reached", "cannot be reached"),
          "there is no such site name": ("have no address", "has no address"),
          "the site name has no address": ("have no address", "has no address")}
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


def _line_problem(p: dict) -> tuple[tuple, dict | None, int] | None:
    """What a line (p: podkop.parse_log's fields) says went wrong -> (the same
    for every line of the same failure, podkop.log_reason, how many failures it
    stands for); None: nothing. Needs no settings, so a line has one answer."""
    from . import podkop       # (podkop imports this module)
    if p["level"] not in ("warn", "error"):
        return None
    msg, r = podkop.raw_line(p["msg"]), podkop.log_reason(p)
    if r and r["vpn"]:
        return ("vpn", r["via"]), r, 1
    if r and (m := podkop.DNS_FAILED.search(msg)):
        # (sing-box logs a burst once, with its last name: the only lines that count for more than one)
        cause = "" if r["cause"] in ("no DNS answer", "no DNS answer in time") else _same(r["cause"])
        return ("dns_name", m[1], cause), r, int(m[2] or 1)
    if m := _DNS_DOWN.search(msg):
        if podkop.NO_INTERFACE in msg and (rule := _resolver_rule(m[1] or m[2])):       # (behind the VPN that is down)
            return ("vpn", rule), None, 1
        return ("dns_server", m[1] or m[2]), None, 1
    if p["level"] != "error":
        return None
    if not r:
        return ("text", p["source"], _same(_said(msg))), None, 1
    if " closed: " in msg:       # (an open connection breaks off for many reasons, one problem for the reader)
        return ("cut", r["via"] or ""), r, 1
    return ("open", r["via"] or "", _FAILS[r["cause"]][0] if r["cause"] in _FAILS else _same(r["cause"])), r, 1


def _same(text: str) -> str:
    return _VARYING.sub("*", _DIALED.sub("", text))[:120]


def _said(msg: str) -> str:
    """A message without sing-box's connection id and podkop's signs in front."""
    return re.sub(r"^(?:\[\d+ [^\]]+\]|\W)+", "", msg)


def problem_key(p: dict) -> str | None:
    """The problem of log_problems a parsed line belongs to, or None."""
    x = _line_problem(p)
    return x and "|".join(x[0])


def log_problems(rows: list[dict], config: dict, events: list[dict], now: float, changes: list[tuple] = ()) -> list[dict]:
    """What stored warnings and errors (rows: {t, line, level}) say, as a few
    problems in plain words (Logs): active ones first, then by count. events:
    the router's VPN events, oldest first; now: the end of the time looked at;
    changes: (when, config) of the applied ones, oldest first."""
    from . import podkop       # (podkop imports this module)
    rules = {s["name"]: s.get("options") or {} for s in config.get("sections", []) if s.get("type") != "settings"}
    found: dict[tuple, dict] = {}
    for row in rows:
        t, p = row["t"], podkop.parse_log(row["line"])
        if not (said := _line_problem(p)):
            continue
        key, r, n = said
        x = found.get(key)
        if x is None:
            x = found[key] = {"count": 0, "first": t, "last": t, "names": {}, "hours": {}, "udp": 0, "why": {}, "silent": False}
        x["count"] += n
        x["first"], x["last"] = min(x["first"], t), max(x["last"], t)
        h = int(t // 3600 * 3600)
        x["hours"][h] = x["hours"].get(h, 0) + n
        x["msg"] = podkop.raw_line(p["msg"])
        x["silent"] = x["silent"] or "provider DNS does not answer" in x["msg"]
        if r:
            x["udp"] += "listen packet" in x["msg"]
            why = x["cause"] = podkop.shorten(_DIALED.sub("", r["cause"]))
            x["why"][why] = x["why"].get(why, 0) + 1
            if r["what"] and r["what"] != "UDP traffic":
                site = r["what"].rpartition(":")[0] or r["what"]
                x["names"][site] = x["names"].get(site, 0) + n

    out = []
    for key, x in found.items():
        what, whose = key[:2]
        kind, detail, page, over, still = what, "", None, False, False
        rule = tag = server = None
        if what == "vpn":
            rule = whose
            own = rules.get(rule, {}).get("interface", VPN_DEV) == VPN_DEV
            title, over = _vpn_title(events if own else [], x["last"], now)
            if sum(k[0] == "vpn" for k in found) > 1:
                title += f" (rule {rule})"
            detail = f"Sites of rule {rule} {'did' if over else 'do'} not open."
            page = "vpn" if own else "rules"
            # is it down until now, with or without new errors? None: not known (without events: the router sends one after a minute)
            still = not over if own and events else None
        elif what in ("dns_name", "dns_server"):
            rule = _resolver_rule(whose)
            page = "rules" if rule else None
            # (dns-server: podkop's name of the main one)
            which = f" of rule {rule}" if rule else "" if whose == "dns-server" else f" {whose}"
            detail = "A site does not open without a DNS answer."
            if what == "dns_name":
                title = "No DNS answer for site names" + (which if rule or not which else f" (DNS server{which})") + (f": {x['cause']}" if key[2] else "")
            elif x["silent"]:
                title = f"The DNS server{which} and the provider's DNS did not answer"
            else:
                title, detail = f"The DNS server{which} did not answer", ""
        elif what == "text":
            kind = "other"
            title = {"sing-box": "", "vpn": "OpenVPN: "}.get(whose, f"{whose}: " if whose else "") + podkop.shorten(_said(x["msg"]))
            page = "vpn" if whose == "vpn" else None
        else:         # connections that did not open, or were cut: through a server, of a rule, direct ones
            kind = "server" if what == "open" and whose not in ("", "direct") else "other"
            # the servers of that time: a change (self-heal) puts another one under the same tag
            used = config if not changes or changes[-1][0] <= x["last"] else next((c for t, c in reversed(changes) if t <= x["last"]), {})
            links, names = podkop.tag_links(used), podkop.tag_names(used)
            tag = whose if podkop.SERVER_TAG.fullmatch(whose) else f"{whose}-out"
            if tag in links or tag == whose:
                rule, server, page = links.get(tag, ("",))[0] or podkop.tag_rule(tag), names.get(tag), "usage"
                twice = server and sum(links[o][0] == rule and names[o] == server for o in links) > 1
                through = f"server {server or tag}{f' ({tag})' if twice else ''} of rule {rule}"
                users = [rule] + [n for n, o in rules.items() if podkop.same_servers(o) == rule]
                detail = f"Some sites of rule{'s' if len(users) > 1 else ''} {', '.join(users)} did not open."
            else:
                tag = None
                if whose not in ("", "direct"):
                    rule, page = whose, "vpn" if rules.get(whose, {}).get("connection_type") == "vpn" else "rules"
            if what == "cut":
                title = (f"Open connections through {through} were cut" if tag else f"Open connections of rule {rule} were cut" if rule
                         else f"Open {'direct ' if whose else ''}connections were cut")
                detail = f"The {'most common ' if len(x['why']) > 1 else ''}reason: {max(x['why'], key=x['why'].get)}."
            elif tag:
                title = f"S{through[1:]} {_FAILS[x['cause']][1]}" if x["cause"] in _FAILS else f"Connections through {through} fail: {x['cause']}"
            else:
                sites = f"Sites of rule {rule}" if rule else "Sites opened directly" if whose else "Some sites"
                title = f"{sites} {_FAILS[x['cause']][0] if x['cause'] in _FAILS else 'do not open: ' + x['cause']}"
                detail = "The DNS server knows no address for these names." if key[2] == "have no address" else ""
        worst = max(x["hours"].items(), key=lambda h: h[1])
        out.append({"key": "|".join(key), "kind": kind, "title": title, "detail": detail, "rule": rule, "tag": tag, "server": server,
                    "count": x["count"], "first": x["first"], "last": x["last"], "active": not over and now - x["last"] < ACTIVE, "still": still,
                    "names": dict(sorted(x["names"].items(), key=lambda n: -n[1])[:10]),
                    "worst_hour": {"t": worst[0], "count": worst[1]}, "udp": x["udp"], "page": page})
    titles = [p["title"] for p in out]
    for p in out:         # one server that had two places
        if p["tag"] and titles.count(p["title"]) > 1:
            p["title"] += f" ({p['tag']})"
    out.sort(key=lambda p: (not p["active"], -p["count"]))
    texts = [p for p in out if p["key"].startswith("text|")]       # (of these there is no end)
    return [p for p in out if p not in texts[10:]]


def _resolver_rule(server: str) -> str | None:
    """The rule whose own DNS server this is (sing-box's name of it)."""
    return server.removesuffix("-domain-resolver") if server.endswith("-domain-resolver") else None
