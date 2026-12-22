"""Notifications about what happened on the routers: a Telegram bot and/or a
webhook (JSON POST), set in Settings. Only the events worth waking up for."""
from __future__ import annotations

import datetime as dt
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("podkop_manager.notify")

DEFAULTS = {"telegram_token": "", "telegram_chat": "", "webhook_url": "", "daily": False,
            "off": [],        # events not sent (their names, see TEXT)
            "quiet": ""}      # "23:00-08:00": Telegram messages arrive without a sound then


def _servers(d: dict) -> str:
    n = len(d.get("borrowed") or [])
    return f"borrowed {n} server{'s' if n != 1 else ''}" if n else "nothing to borrow"


def _lists_from(src) -> str:
    return {"manager": "the manager's copy", "router": "the router's copy"}.get(src, f"a download from {src}")


LISTS_WHY = {"failed": "GitHub or DNS did not answer", "partial": "some lists failed", "hung": "the update hung"}

# event -> text; an event that is not here is not sent
TEXT = {
    "group_down": lambda d: f"{d.get('section')}: no server answers ({_servers(d)})",
    "group_recovered": lambda d: f"{d.get('section')}: its servers answer again",
    "strict_closed": lambda d: f"{d.get('section')}: kill switch closed, connections are refused",
    "strict_open": lambda d: f"{d.get('section')}: kill switch open again",
    "podkop_down": lambda d: "podkop is down" + (f": {d['failsafe']}" if d.get("failsafe") else ""),
    "podkop_up": lambda d: "podkop is up again",
    "recovered": lambda d: f"watchdog: {d.get('action') or 'podkop restarted'}",
    "recovery_failed": lambda d: f"watchdog could not bring podkop back: {d.get('reason') or ''}",
    "recovery_gave_up": lambda d: "watchdog gave up after 3 tries in an hour",
    "vpn_down": lambda d: "VPN is down" + (f": {d['last']}" if d.get("last") else "") + ("" if d.get("running") else " (OpenVPN is not running)"),
    "vpn_up": lambda d: "VPN is up again",
    "server_down": lambda d: f"{d.get('section')}: watched server {d.get('name') or d.get('server')} does not answer (3 tests in a row)",
    "server_up": lambda d: f"{d.get('section')}: watched server {d.get('name')} answers again"
                           + (f" after {span(d['down_for'])}" if isinstance(d.get("down_for"), (int, float)) else ""),
    "server_switched": lambda d: f"{d.get('section')}: {d.get('from_name') or d.get('from')} "
                                 + ("failed podkop's test; " if d.get("reason") == "test" else f"did not open {d.get('site')}; ")
                                 + f"switched to {d.get('to_name') or d.get('to')}"
                                 + (", held there" if d.get("held") else f" for {span(d.get('lease') or 1800)}"),
    "group_degraded": lambda d: f"{d.get('section')}: its servers keep failing real connections "
                                f"({d.get('bursts')} bursts in {d.get('minutes')} min: {', '.join(d.get('servers') or [])})",
    "lists_restored": lambda d: f"podkop's IP lists did not download ({LISTS_WHY.get(d.get('why'), d.get('why'))}); "
                                f"{d.get('count')} subnets put back from {_lists_from(d.get('from'))}",
    "podkop_restart_sites": lambda d: f"sites of {', '.join(d.get('rules') or [])} did not open for {d.get('minutes')} min "
                                      "while other rules worked; podkop restarted",
    "podkop_restart_failed": lambda d: f"podkop could not be restarted for {', '.join(d.get('rules') or [])}: {d.get('message') or ''}",
    "server_bad": lambda d: f"{d.get('rule')}: {d.get('server')} failed real connections twice in a day; "
                            "kept out of the nightly pick and of moves for 7 days",
    "zapret_removed": lambda d: "zapret was removed from the router (agent 0.32): its rules use their servers",
    "settings_failed": lambda d: "the loaded config's settings were set only partly: " + "; ".join(d.get("failed") or []),
    "group_stuck": lambda d: f"{d.get('section')}: sing-box kept {d.get('server')}, which does not answer, although another server did; podkop is restarted",
    "clash_api_silent": lambda d: "sing-box runs but does not answer; podkop is restarted",
    "reverted": lambda d: f"a change was reverted: {d.get('reason') or d.get('message') or ''}",
    "revert_failed": lambda d: "a change failed and could not be reverted",
    "apply_interrupted": lambda d: "an apply was interrupted; the settings before it are back",
    "schedule_failed": lambda d: f"scheduled change #{d.get('version')} not applied: {d.get('message') or ''}",
    "change_not_applied": lambda d: f"change #{d.get('version')} ({d.get('trigger')}) ended as {d.get('state')}: {d.get('message') or ''}",
    "probe_failed": lambda d: f"the {d.get('trigger') or ''} probe failed: {d.get('message') or ''}",
    "probe_not_started": lambda d: f"the nightly probe did not start: {d.get('message') or ''}",
    "probe_apply_failed": lambda d: f"the probe's servers were not applied: {d.get('message') or ''}",
    "heal_probe_failed": lambda d: f"the self-heal probe failed: {d.get('message') or ''}",
    "safe_mode": lambda d: f"safe mode: plain podkop without the agent's additions ({d.get('reason') or ''})"
                           + (", kept only if it helps" if d.get("trial") else ""),
    "safe_mode_confirmed": lambda d: "safe mode stays: the protected rules work with plain podkop; look at the agent before leaving it",
    "safe_mode_off": lambda d: f"safe mode off: {d.get('reason') or ''}",
    "protect_refused": lambda d: f"a change of a protected rule ({', '.join(d.get('sections') or [])}) by the agent was refused",
    "sentinel_restart": lambda d: "podkop-agent's daemon stood still and was restarted by podkop-sentinel",
    "agent_stuck": lambda d: "podkop-agent's watchdog on the router stands still (no restart of podkop, no kill switch updates); "
                             "restart it: /etc/init.d/podkop-agent restart",
    "agent_ok": lambda d: "podkop-agent's watchdog runs again",
    "fds_high": lambda d: f"sing-box holds {d.get('open')} of {d.get('limit')} open files: when they run out, DNS stops for the whole network; "
                          "restart podkop if it keeps climbing",
    "fds_ok": lambda d: f"sing-box's open files are back to {d.get('open')}",
    "router_offline": lambda d: f"the manager cannot reach the router: {d.get('message') or ''}",
    "router_online": lambda d: "the router answers again",
    "backup_failed": lambda d: f"the daily backup failed, tried again every hour: {d.get('message') or ''}",
}


def span(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def text(router: str, event: str, data: dict) -> str | None:
    f = TEXT.get(event)
    if not f:
        return None
    try:
        return f"{router}: {f(data or {})}".strip().rstrip(":")[:1000]
    except Exception:  # noqa: BLE001 - an event with unexpected fields still gets through
        return f"{router}: {event}"


def configured(s: dict) -> bool:
    return bool((s.get("telegram_token") and s.get("telegram_chat")) or s.get("webhook_url"))


def channels(s: dict) -> set[str]:
    return ({"telegram"} if s.get("telegram_token") and s.get("telegram_chat") else set()) | ({"webhook"} if s.get("webhook_url") else set())


def quiet_now(s: dict, now: dt.datetime | None = None) -> bool:
    """Inside the quiet hours ("23:00-08:00", over midnight too)."""
    q = str(s.get("quiet") or "")
    try:
        a, b = (dt.time.fromisoformat(x.strip()) for x in q.split("-"))
    except ValueError:
        return False
    t = (now or dt.datetime.now()).time()
    return a <= t < b if a <= b else (t >= a or t < b)


def send(s: dict, message: str, payload: dict | None = None, only: set[str] | None = None, silent: bool = False) -> dict[str, str]:
    """Blocking (run it in a thread). only: these channels (the ones that failed
    before), all by default. Returns {channel: error} for those that failed."""
    errors: dict[str, str] = {}
    want = channels(s) if only is None else channels(s) & only
    if "telegram" in want:
        try:
            body = urllib.parse.urlencode({"chat_id": s["telegram_chat"], "text": message, "disable_web_page_preview": "true",
                                           **({"disable_notification": "true"} if silent else {})}).encode()
            with urllib.request.urlopen(f"https://api.telegram.org/bot{s['telegram_token']}/sendMessage", body, timeout=20) as r:
                r.read()
        except urllib.error.HTTPError as e:
            errors["telegram"] = f"Telegram: {e.code} {e.read()[:200].decode(errors='replace')}"
        except Exception as e:  # noqa: BLE001 - any odd address or answer is one failed channel, not a dead alert
            errors["telegram"] = f"Telegram: {e}"
    if "webhook" in want:
        try:
            req = urllib.request.Request(s["webhook_url"], json.dumps({"text": message, **(payload or {})}).encode(),
                                         {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
        except urllib.error.HTTPError as e:
            errors["webhook"] = f"webhook: {e.code}"
        except Exception as e:  # noqa: BLE001
            errors["webhook"] = f"webhook: {e}"
    return errors
