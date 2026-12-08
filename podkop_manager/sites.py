"""Site checks: every N seconds the router opens a few of each rule's sites the
way a LAN device does (its DNS, then HTTPS through podkop), and a rule is
"working" only while they answer.

A site answers when the router's DNS gives it one of podkop's addresses
(198.18.0.0/15: the traffic goes into podkop) and the HTTPS request gets any
HTTP answer (a 403 or a 404 is the site answering). A real address from the
DNS means the traffic goes around podkop, unless the address is in one of
podkop's subnet lists (the agent says so: "subnet").
"""
from __future__ import annotations

import re

DEFAULTS = {"enabled": True, "interval": 60, "domains": {}, "auto_switch": True}
INTERVALS = (30, 60, 120, 300, 600)
PER_RULE = 3          # sites a rule may be given
AUTO = 1              # sites taken from a rule by itself: its first domain (often the site itself;
                      # later ones are often CDN names without a site, e.g. facebook.net)
MAX_DOMAINS = 64      # sites in one check (the agent takes no more)
CHECKED_TYPES = ("proxy", "vpn")

# a site of each community list that is about one service; lists of many
# services (russia_inside, geoblock, ...) have none: give their rule addresses
COMMUNITY = {
    "youtube": ["www.youtube.com"],
    "meta": ["www.instagram.com", "www.facebook.com"],
    "twitter": ["x.com"],
    "discord": ["discord.com"],
    "telegram": ["web.telegram.org"],
    "tiktok": ["www.tiktok.com"],
    "google_ai": ["gemini.google.com"],
    "google_play": ["play.google.com"],
    "hdrezka": ["rezka.ag"],
    "roblox": ["www.roblox.com"],
    "cloudflare": ["www.cloudflare.com"],
}

NAME = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")

# curl's exit codes, as words
CURL = {7: "connection failed", 28: "no answer in 10 s", 35: "TLS failed", 52: "empty answer", 56: "connection dropped",
        60: "certificate not trusted", 6: "no address from the router's DNS"}


# switching a rule to another of its servers (agent server-switch)
SWITCH_AFTER = 2         # site checks in a row in which none of the rule's sites opened
ERRORS = 3               # ... or this many timeouts of its server in sing-box's log
ERRORS_SECONDS = 300     # ... within this time
SWITCH_LEASE = 1800      # s on the other server, then podkop's own choice again
SWITCH_PAUSE = 300       # s between two tries for one rule
NONE_PAUSE = 1800        # ... after a try in which none of its servers opened the site
# errors of a server in sing-box's log that count (the server itself fails: every destination through it)
SERVER_ERRORS = ("deadline exceeded", "i/o timeout", "connection reset by peer", ": eof")

# a rule held on its server (1.67): it stays there while its sites open
HOLD_RETRY = 60          # s between two tries to hold one rule again (after a reload, say)
HOLD_SITE = "www.gstatic.com"    # tested with when the rule has no site of its own

# bad servers (1.67): a server whose real connections fail in bursts is kept out
BAD_BURSTS = 2           # bursts (ERRORS in ERRORS_SECONDS to 2 destinations) ...
BAD_WINDOW = 86400       # ... within a day
BAD_DAYS = 7             # kept out of the nightly pick and of moves for this long
LINE_TAGS = 3            # this many servers failing at once: the line, not the servers


def is_fake(ip: str) -> bool:
    """One of podkop's addresses (198.18.0.0/15)."""
    return ip.startswith(("198.18.", "198.19."))


def settings(value: dict) -> dict:
    """Checked settings: {enabled, interval, domains: {rule: [names]}}; raises ValueError."""
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("unknown site check setting")
    out = dict(DEFAULTS, **value)
    for k in ("enabled", "auto_switch"):
        if not isinstance(out[k], bool):
            raise ValueError(f"{k} must be true or false")
    if out["interval"] not in INTERVALS or isinstance(out["interval"], bool):
        raise ValueError(f"interval must be one of {', '.join(map(str, INTERVALS))} seconds")
    doms = out["domains"]
    if not isinstance(doms, dict) or len(doms) > 64:
        raise ValueError("domains must be {rule: [site names]}")
    clean = {}
    for rule, names in doms.items():
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", str(rule)) or not isinstance(names, list):
            raise ValueError(f"bad rule {rule!r}")
        names = [str(n).strip().lower() for n in names if str(n).strip()]
        bad = [n for n in names if not NAME.fullmatch(n)]
        if bad:
            raise ValueError(f"{rule}: not a site name: {bad[0][:80]}")
        if len(names) > PER_RULE:
            raise ValueError(f"{rule}: up to {PER_RULE} sites")
        clean[rule] = list(dict.fromkeys(names))
    out["domains"] = clean
    return out


def _as_list(v) -> list[str]:
    return v if isinstance(v, list) else [v] if isinstance(v, str) and v else []


def own_domains(options: dict) -> list[str]:
    """The domains a rule lists itself (its list and its text), as site names."""
    words = []
    for v in _as_list(options.get("user_domains")):
        words += v.split()
    for line in "\n".join(_as_list(options.get("user_domains_text"))).splitlines():
        words += line.split("#", 1)[0].replace(",", " ").split()
    out = []
    for w in words:
        w = w.strip().lower().lstrip("*").lstrip(".")
        if NAME.fullmatch(w):
            out.append(w)
    return list(dict.fromkeys(out))


def _covered(name: str, domains: list[str]) -> bool:
    return any(name == d or name.endswith("." + d) for d in domains)


def picks(config: dict, chosen: dict[str, list[str]]) -> dict[str, dict]:
    """{rule: {domains, auto}} for the proxy and VPN rules: the sites given for
    the rule, or its first own domain (one an earlier rule does not catch
    first), or its community list's site. No sites: nothing to check."""
    out, earlier = {}, []
    for s in config.get("sections", []):
        if s.get("type") != "section":
            continue
        o = s.get("options") or {}
        own = own_domains(o)
        if o.get("connection_type") in CHECKED_TYPES:
            if s["name"] in chosen:
                out[s["name"]] = {"domains": chosen[s["name"]], "auto": False}
            else:
                auto = [d for d in own if not _covered(d, earlier)]
                for lst in _as_list(o.get("community_lists")):
                    auto += COMMUNITY.get(lst, [])
                out[s["name"]] = {"domains": list(dict.fromkeys(auto))[:AUTO], "auto": True}
        earlier += own
    return out


def site_result(r: dict) -> dict:
    """One site's answer from the router -> {ok, text}."""
    ip, code = r.get("ip") or "", r.get("code") or 0
    if not ip:
        return {"ok": False, "text": CURL[6]}
    if not is_fake(ip) and not r.get("subnet"):      # (in podkop_subnets: a rule by subnet takes it)
        return {"ok": False, "text": f"the router's DNS gave its real address {ip}: it goes around podkop"}
    if r.get("exit") == 0:
        return {"ok": True, "text": f"HTTP {code}, {r.get('seconds', 0):.1f} s"}
    # (through podkop: another server may open it)
    return {"ok": False, "text": CURL.get(r.get("exit"), f"curl error {r.get('exit')}"), "server": True}


def verdict(domains: list[str], answers: dict) -> dict:
    """A rule from its sites' answers: {state: ok|warn|bad|none, text, sites: {name: {ok, text}}}.
    none: nothing to check, or no answer for any of its sites (not checked)."""
    if not domains:
        return {"state": "none", "text": "no site to check: add one under Connection health → Protection and settings", "sites": {}}
    sites = {d: site_result(answers[d]) for d in domains if d in answers}
    if not sites:
        return {"state": "none", "text": "sites not checked", "sites": {}}
    bad = [d for d, x in sites.items() if not x["ok"]]
    if not bad:
        return {"state": "ok", "text": "working: " + ", ".join(sites), "sites": sites}
    text = "; ".join(f"{d}: {sites[d]['text']}" for d in bad)
    return {"state": "bad" if len(bad) == len(sites) else "warn", "text": text, "sites": sites}
