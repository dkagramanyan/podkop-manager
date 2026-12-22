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

DEFAULTS = {"enabled": True, "interval": 60, "domains": {}, "auto_switch": True, "auto_restart": True, "restart_after": 600}
INTERVALS = (30, 60, 120, 300, 600)
# restarting podkop (1.69): a rule whose sites have not opened for restart_after
# seconds while another rule's do (a stuck sing-box, podkop's IP lists gone)
RESTART_AFTERS = (300, 600, 900, 1800)
RESTART_PAUSE = 3600     # s between two such restarts of one router
RESTART_RETRY = 300      # ... after one the router refused as busy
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

# well-known sites: when a rule lists one of these domains, it is checked with
# this site (its first domain is often a CDN name without a website: akamaihd.net)
KNOWN = {"google.com": "www.google.com", "youtube.com": "www.youtube.com", "instagram.com": "www.instagram.com",
         "facebook.com": "www.facebook.com", "apple.com": "www.apple.com", "chatgpt.com": "chatgpt.com",
         "openai.com": "chatgpt.com", "claude.ai": "claude.ai", "anthropic.com": "www.anthropic.com",
         "github.com": "github.com", "x.com": "x.com", "telegram.org": "web.telegram.org", "netflix.com": "www.netflix.com"}
SKIP_AFTER = 2           # rounds in which an auto-picked site alone failed (other rules on its server opened theirs)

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
UDP = "(udp)"            # the destination of a failed UDP relay (sing-box names none): the server itself
RECENT = 1800            # s a server that failed in a burst is not chosen again for its rule
DEGRADED_BURSTS = 3      # bursts on a rule's servers ...
DEGRADED_SPAN = 600      # ... spread over at least this long (within DEGRADED_WINDOW): one alert
DEGRADED_WINDOW = 1800
DEGRADED_QUIET = 3600    # s before the same rule is reported again


def is_fake(ip: str) -> bool:
    """One of podkop's addresses (198.18.0.0/15)."""
    return ip.startswith(("198.18.", "198.19."))


def settings(value: dict) -> dict:
    """Checked settings: {enabled, interval, domains: {rule: [names]}}; raises ValueError."""
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("unknown site check setting")
    out = dict(DEFAULTS, **value)
    for k in ("enabled", "auto_switch", "auto_restart"):
        if not isinstance(out[k], bool):
            raise ValueError(f"{k} must be true or false")
    if out["interval"] not in INTERVALS or isinstance(out["interval"], bool):
        raise ValueError(f"interval must be one of {', '.join(map(str, INTERVALS))} seconds")
    if out["restart_after"] not in RESTART_AFTERS or isinstance(out["restart_after"], bool):
        raise ValueError(f"restart_after must be one of {', '.join(map(str, RESTART_AFTERS))} seconds")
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


def _site_like(name: str) -> bool:
    """A name that is likely a website: example.com or www.example.com (not cdn.x.example.net)."""
    return name.count(".") == 1 or name.startswith("www.")


def candidates(own: list[str]) -> list[str]:
    """A rule's own domains in the order they are tried as its site: the
    well-known sites first, then names like example.com, then the rest."""
    known = [KNOWN[d] for d in own if d in KNOWN]
    return list(dict.fromkeys(known + [d for d in own if _site_like(d)] + own))


def picks(config: dict, chosen: dict[str, list[str]], skip: dict[str, set] | None = None) -> dict[str, dict]:
    """{rule: {domains, auto}} for the proxy and VPN rules: the sites given for
    the rule, or its own domain that looks most like a website (one an earlier
    rule does not catch first, not in skip[rule]), or its community list's
    site. No sites: nothing to check."""
    out, earlier, skip = {}, [], skip or {}
    for s in config.get("sections", []):
        if s.get("type") != "section":
            continue
        o = s.get("options") or {}
        own = own_domains(o)
        if o.get("connection_type") in CHECKED_TYPES:
            if s["name"] in chosen:
                out[s["name"]] = {"domains": chosen[s["name"]], "auto": False}
            else:
                auto = [d for d in candidates(own) if not _covered(d, earlier)]
                for lst in _as_list(o.get("community_lists")):
                    auto += COMMUNITY.get(lst, [])
                left = [d for d in auto if d not in skip.get(s["name"], ())]
                auto = left or auto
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
    if r.get("exit") == 60:     # the site's certificate is for other names: the site, not the server
        return {"ok": False, "text": CURL[60], "site": True}
    # (through podkop: another server may open it)
    return {"ok": False, "text": CURL.get(r.get("exit"), f"curl error {r.get('exit')}"), "server": True, "exit": r.get("exit")}


def verdict(domains: list[str], answers: dict) -> dict:
    """A rule from its sites' answers: {state: ok|warn|bad|none, text, sites: {name: {ok, text}}}.
    none: nothing to check, or no answer for any of its sites (not checked)."""
    if not domains:
        return {"state": "none", "text": "no site to check: add one under Connection health → Protection and settings", "sites": {}}
    sites = {d: site_result(answers[d]) for d in domains if d in answers}
    if not sites:
        return {"state": "none", "text": "sites not checked", "sites": {}}
    return _state(sites)


def _state(sites: dict) -> dict:
    bad = [d for d, x in sites.items() if not x["ok"]]
    if bad and all(sites[d].get("site") for d in bad) and len(bad) == len(sites):
        return {"state": "none", "text": "; ".join(f"{d}: {sites[d]['text']}" for d in bad)
                + ": the site itself, not the connection", "sites": sites}
    bad = [d for d in bad if not sites[d].get("site")]
    if not bad:
        return {"state": "ok", "text": "working: " + ", ".join(d for d, x in sites.items() if x["ok"]), "sites": sites}
    text = "; ".join(f"{d}: {sites[d]['text']}" for d in bad)
    return {"state": "bad" if len(bad) == len(sites) else "warn", "text": text, "sites": sites}


def blame(rules: dict[str, dict], servers: dict[str, str], vpn: set | frozenset = frozenset()) -> dict[str, dict]:
    """Rules sharing a server (segments that send their traffic through main's
    group): a site that failed while another rule on the same server opened
    its site in the same round failed by itself, not because of the server.
    Those sites are marked site (not server) and the rules' states recomputed.
    A VPN rule (vpn) has no server to compare with: a TLS failure there came
    back through its tunnel, so the site answered, badly.
    servers: rule -> the server (sing-box tag) its traffic uses now."""
    working = {servers[r] for r, v in rules.items() if r in servers and any(x["ok"] for x in v["sites"].values())}
    out = {}
    for rule, v in rules.items():
        if rule in servers and servers[rule] in working:
            why, hit = " (other rules on this server work)", lambda x: True
        elif rule in vpn:
            why, hit = "", lambda x: x.get("exit") == 35
        else:
            out[rule] = v
            continue
        marked = {d: (dict(x, site=True, server=False, text=x["text"] + why)
                      if not x["ok"] and x.get("server") and hit(x) else x) for d, x in v["sites"].items()}
        out[rule] = {k: x for k, x in v.items() if k not in ("state", "text", "sites")} | _state(marked)
    return out
