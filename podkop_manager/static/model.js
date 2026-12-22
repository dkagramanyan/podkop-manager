// model.js: part of podkop-manager's web interface (see app.js)

import { S } from "./state.js";
import { ago, asList, h, isLink, longWhen, plural } from "./ui.js";
import { countryName } from "./usage.js";

// --- podkop's settings: rules, diffs, labels -----------------------------------------------

export const INTERNAL = () => new Set((S.schema && S.schema.internal) || ["shutdown_correctly"]);
export const sectionsOf = (config) => ((config && config.sections) || []);
export const rulesOf = (config) => sectionsOf(config).filter((s) => s.type === "section");
export const bySection = (config) => new Map(sectionsOf(config).map((s) => [s.name, s]));
export const same = (a, b) => JSON.stringify(a === undefined ? null : a) === JSON.stringify(b === undefined ? null : b);

// what changes from a to b, entry by entry like the manager's podkop.diff
export function configDiff(a, b) {
  const out = [], A = bySection(a), B = bySection(b), internal = INTERNAL();
  for (const [n, s] of B) if (!A.has(n)) out.push({ section: n, change: "added", type: s.type, options: s.options || {} });
  for (const n of A.keys()) if (!B.has(n)) out.push({ section: n, change: "removed" });
  for (const [n, s] of B) {
    if (!A.has(n)) continue;
    const oo = A.get(n).options || {}, no = s.options || {};
    for (const k of [...Object.keys(oo), ...Object.keys(no).filter((k) => !(k in oo))]) {
      if (!internal.has(k) && !same(oo[k], no[k])) out.push({ section: n, option: k, change: "changed", old: oo[k], new: no[k] });
    }
  }
  const oa = [...A.keys()].filter((n) => B.has(n)), ob = [...B.keys()].filter((n) => A.has(n));
  if (!same(oa, ob)) out.push({ change: "order", old: oa, new: ob });
  return out;
}

export const FRIENDLY = {
  connection_type: "Sends to", proxy_config_type: "Servers", proxy_string: "Server", selector_proxy_links: "Servers",
  urltest_proxy_links: "Servers", urltest_fallback_links: "Fallback servers", outbound_json: "sing-box JSON",
  urltest_check_interval: "Check every", urltest_tolerance: "Switch only if faster by", urltest_testing_url: "Testing URL",
  urltest_download_check: "Download check", urltest_download_url: "Download check URL",
  community_lists: "Community lists", user_domain_list_type: "Your domains", user_domains: "Your domains",
  user_domains_text: "Your domains", user_subnet_list_type: "Your subnets", user_subnets: "Your subnets",
  user_subnets_text: "Your subnets", remote_domain_lists: "Domain lists from URLs", remote_subnet_lists: "Subnet lists from URLs",
  local_domain_lists: "Domain list files", local_subnet_lists: "Subnet list files", interface: "VPN interface",
  source_network_interfaces: "Which devices", routing_excluded_ips: "IPs never routed", dns_type: "DNS protocol",
  bootstrap_dns_server: "Bootstrap server", dns_rewrite_ttl: "Rewrite TTL", update_interval: "Update lists every",
};

export function optionDef(section, opt) {
  if (!S.schema) return null;
  return (section === "settings" ? S.schema.settings : S.schema.section).find((d) => d.name === opt) || null;
}

export const optionLabel = (section, opt) => FRIENDLY[opt] || (optionDef(section, opt) || {}).label || opt;

// what a rule matches, in a few words
export function ruleMatches(sec) {
  const o = sec.options || {}, parts = [];
  const lists = asList(o.community_lists);
  if (lists.length === 1) parts.push(`community ${lists[0]}`);
  else if (lists.length && lists.length <= 3) parts.push(lists.join(", "));
  else if (lists.length) parts.push(`${lists.length} community lists`);
  const count = (type, list, text) => (o[type] === "dynamic" ? asList(o[list]).length
    : o[type] === "text" ? String(o[text] || "").split(/[\s,]+/).filter(Boolean).length : 0);
  const d = count("user_domain_list_type", "user_domains", "user_domains_text");
  const n = count("user_subnet_list_type", "user_subnets", "user_subnets_text");
  if (d) parts.push(plural(d, "domain"));
  if (n) parts.push(plural(n, "subnet"));
  const remote = asList(o.remote_domain_lists).length + asList(o.remote_subnet_lists).length;
  const local = asList(o.local_domain_lists).length + asList(o.local_subnet_lists).length;
  if (remote) parts.push(plural(remote, "remote list"));
  if (local) parts.push(plural(local, "list file"));
  return parts.join(", ") || "nothing yet";
}

// where a rule sends traffic: [text, chip class]
export function ruleDest(sec) {
  const o = sec.options || {};
  switch (o.connection_type) {
    case "vpn": return [`VPN ${o.interface || ""}`.trim(), "vpn"];
    case "block": return ["Block", "block"];
    case "exclusion": return ["Direct", "direct"];
    case "proxy": {
      const pt = o.proxy_config_type || "url";
      if (pt === "urltest") return [`Proxy, fastest of ${asList(o.urltest_proxy_links).length}`, ""];
      if (pt === "selector") return [`Proxy, choice of ${asList(o.selector_proxy_links).length}`, ""];
      if (pt === "outbound") return ["Proxy, sing-box JSON", ""];
      return ["Proxy, one server", ""];
    }
    default: return [o.connection_type || "not set", "direct"];
  }
}

export const destChip = (sec) => { const [text, cls] = ruleDest(sec); return h("span", { class: `dest ${cls}` }, text); };

// the server a rule uses now: {text, mode}
export function ruleNow(rt, sec, devices) {
  const o = sec.options || {};
  if (o.connection_type === "block") return { text: "–" };
  if (o.connection_type === "exclusion") return { text: "not through podkop" };
  if (o.connection_type === "vpn") {
    const ok = !devices || devices.includes(o.interface);
    return { text: ok ? o.interface || "–" : `${o.interface} not found`, bad: !ok };
  }
  if (!rt.proxies) return { text: "–" };
  const groups = rt.proxies.groups || [];
  const g = groups.find((x) => x.name === `${sec.name}-out`);
  if (!g) return { text: "–" };
  if (g.now === `${sec.name}-strict-out`) return { text: "kill switch closed: no server answers, connections refused", bad: true, mode: "kill switch" };
  const ut = groups.find((x) => x.name === `${sec.name}-urltest-out`);
  const tag = g.now === `${sec.name}-urltest-out` && ut ? ut.now : g.now;
  const server = (rt.proxies.servers || []).find((x) => x.name === tag);
  const pinned = ((rt.status && rt.status.pins) || []).some((p) => p.section === sec.name);
  const sw = ((rt.status && rt.status.switched) || []).find((p) => p.section === sec.name && p.server === tag);
  const name = (rt.names || {})[tag] || tag;
  // kept: held on its server while it works (1.67); switched: moved for a while
  return { text: server && server.delay ? `${name}, ${server.delay} ms` : name,
    mode: pinned ? "pinned" : sw ? (sw.hold ? "kept" : "switched") : o.proxy_config_type === "urltest" ? "auto" : "" };
}

// is the rule working now, in one word and one reason: {cls: ok|warn|bad|"", text}
// (self-heal's dead groups, the kill switch, watched servers)
export function ruleHealth(rt, sec) {
  const o = sec.options || {}, st = (rt && rt.status) || {};
  if (!rt || !rt.online) return { cls: "", text: "" };
  if (["block", "exclusion"].includes(o.connection_type)) return { cls: "", text: "" };
  const groups = ((rt.proxies || {}).groups) || [];
  const g = groups.find((x) => x.name === `${sec.name}-out`);
  if (g && g.now === `${sec.name}-strict-out`) return { cls: "bad", text: "kill switch closed: no server answers" };
  if ((((st.heal || {}).groups || {})[sec.name] || {}).reported) return { cls: "bad", text: "none of its servers answers" };
  const down = ((st.watched || []).filter((x) => x.section === sec.name && x.state === "down"));
  if (down.length) return { cls: "warn", text: `watched server ${down.map((x) => x.name).join(", ")} does not answer` };
  if (o.connection_type === "proxy" && !g) return { cls: "", text: "" };
  // green only while the rule's sites answer through podkop (site checks)
  const sc = rt.sites || {};
  if (sc.off) return { cls: "ok", text: "working (site checks off)" };
  if (sc.unsupported) return { cls: "gray", text: "not checked: site checks need podkop-agent 0.35.0 (Update agent)" };
  const r = (sc.rules || {})[sec.name];
  if (!sc.t || !r) return { cls: "gray", text: sc.error ? `site check failed: ${sc.error}` : "sites not checked yet" };
  if (Date.now() / 1000 - sc.t > 3 * (sc.interval || 60) + 60) return { cls: "gray", text: `sites last checked ${ago(sc.t)}${sc.error ? `: ${sc.error}` : ""}` };
  if (r.state === "none") return { cls: "gray", text: r.text };
  // switched to another of its servers for a while (its own did not open its sites)
  const sw = ((st.switched) || []).find((x) => x.section === sec.name);
  const nm = (t) => (rt.names || {})[t] || t;
  const note = !sw ? "" : sw.hold ? (sw.from && sw.from !== sw.server ? `; moved from ${nm(sw.from)}, kept on ${nm(sw.server)}` : "")
    : `; switched from ${nm(sw.from)} to ${nm(sw.server)} until ${new Date(sw.until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
  return { cls: r.state, text: r.text + note };
}

// where a rule's traffic leaves to the internet: "DE, Germany · 203.0.113.5"
export function ruleExit(rt, sec) {
  const e = (rt.exits || {})[sec.name];
  if (!e) return null;
  if (e.error) return h("span", { class: "small muted", title: e.error }, "Exit IP unknown");
  const place = [e.city, e.org].filter(Boolean).join(", ");
  return h("span", { class: "small muted", title: place || null },
    `${e.country ? `${e.country}, ${countryName(e.country)} · ` : ""}${e.ip}`);
}

// the version the router runs now, by its fingerprint
export const runningVersion = (rt, versions) => (rt.status
  ? (versions || []).find((v) => v.fingerprint_after && v.fingerprint_after === rt.status.fingerprint) : null);

// "claude.ai in main, new rule banks_direct" from a diff
export function diffSummary(diff) {
  const parts = diff.map((d) => {
    if (d.change === "added") return `new rule ${d.section}`;
    if (d.change === "removed") return `rule ${d.section} removed`;
    if (d.change === "order") return "rule order";
    const added = asList(d.new).filter((x) => !asList(d.old).includes(x));
    if (Array.isArray(d.new) && added.length === 1 && !isLink(added[0])) return `${added[0]} in ${d.section}`;
    return `${d.section}: ${optionLabel(d.section, d.option).toLowerCase()}`;
  });
  const uniq = [...new Set(parts)];
  return uniq.slice(0, 3).join(", ") + (uniq.length > 3 ? ` and ${uniq.length - 3} more` : "");
}

// --- events ---------------------------------------------------------------------------------

export const EVENT_TEXT = {
  applied: (d) => (d.hot ? (d.reloaded === false ? "Servers applied, nothing for sing-box to reload" : "Servers applied, sing-box reloaded them without a podkop restart") : d.restarted ? "Settings applied, podkop restarted" : "Settings saved, podkop is stopped"),
  reverted: (d) => `Change undone: ${d.reason}`,
  revert_failed: (d) => `Change failed and podkop does not run with the old settings either: ${d.revert_reason}`,
  apply_interrupted: (d) => d.message || "A change was cut off (reboot?): the old settings are back",
  imported: (d) => `Added without changing podkop: its settings are in Configs ("${d.config}")${d.keys ? `, ${plural(d.keys, "subscription")} in Keys` : ""}${(d.rules || []).length ? `, ${d.rules.join(" and ")} take links from probe` : ""}`,
  probe_cron_off: () => "podkop-probe no longer runs by itself on the router: the manager runs it",
  podkop_down: (d) => `podkop is down${d.failsafe ? ": " + d.failsafe : ""}`,
  podkop_up: () => "podkop is up again",
  recovered: (d) => `Watchdog: ${d.action}`,
  recovery_failed: (d) => `Watchdog could not bring podkop back: ${d.reason}`,
  recovery_gave_up: () => "Watchdog gave up: 3 tries in the last hour",
  change_not_applied: (d) => `Change #${d.version} (${d.trigger === "probe" ? "the probe's servers" : "scheduled"}) was not applied: ${d.state}${d.message ? `, ${d.message}` : ""}`,
  probe_failed: (d) => `The ${d.trigger || ""} probe failed: ${d.message || ""}`,
  router_offline: (d) => `The manager cannot reach the router: ${d.message || ""}`,
  router_online: () => "The router answers again",
  clash_api_silent: (d) => `sing-box runs but has not answered for ${d.seconds} s; podkop is restarted`,
  vpn: (d) => (d.enabled ? "VPN turned on" : "VPN turned off"),
  vpn_allow: (d) => { const n = Object.values(d.allow || {}).flat().length; return n ? `VPN limited to ${n} device address${n === 1 ? "" : "es"}` : "VPN open to every device"; },
  vpn_down: (d) => `VPN is down${d.last ? `: ${d.last}` : ""}${d.running ? "" : " (OpenVPN is not running)"}`,
  vpn_up: (d) => `VPN is up again${d.address ? `, ${d.address}` : ""}`,
  settings_on: (d) => `From the applied config: ${(d.done || []).join("; ")}`,
  settings_failed: (d) => `From the applied config: ${(d.done || []).join("; ") || "nothing"} set; not: ${(d.failed || []).join("; ")}`,
  server_down: (d) => `${d.section}: watched server ${d.name || d.server} does not answer (3 tests in a row)`,
  server_up: (d) => `${d.section}: watched server ${d.name} answers again${d.down_for ? ` after ${Math.round(d.down_for / 60)} min` : ""}`,
  server_switched: (d) => `${d.section}: ${d.from_name || d.from} ${d.reason === "test" ? "failed podkop's test" : `did not open ${d.site}`}; switched to ${d.to_name || d.to}${d.held ? ", held there" : ` for ${Math.round((d.lease || 1800) / 60)} min`}`,
  group_degraded: (d) => `${d.section}: its servers keep failing real connections (${d.bursts} bursts in ${d.minutes} min: ${(d.servers || []).join(", ")})`,
  server_not_moved: (d) => `${d.section}: ${d.why}; not moved to another server: ${d.reason}`,
  lists_restored: (d) => `podkop's IP lists did not download (${LISTS_WHY[d.why] || d.why}); ${d.count} subnets put back from ${listsFrom(d.from)}`,
  podkop_restart_sites: (d) => `Sites of ${(d.rules || []).join(", ")} did not open for ${d.minutes} min while other rules worked; podkop restarted`,
  podkop_restart_failed: (d) => `podkop could not be restarted for ${(d.rules || []).join(", ")}: ${d.message || ""}`,
  server_bad: (d) => `${d.rule}: ${d.server} failed real connections twice in a day; kept out of the nightly pick and of moves for 7 days`,
  server_switch_ended: (d) => `${d.section}: back to automatic choice${d.reason === "time" ? "" : d.reason === "asked" ? " (asked)" : " (its servers were reloaded)"}`,
  watched: (d) => (d.servers ? `${plural(d.servers, "server")} watched` : "No server watched"),
  zapret_removed: () => "zapret removed from the router (agent 0.32): its rules use their servers",
  vpn_restart: (d) => `VPN: gateway ${d.gateway} stopped answering, reconnecting`,
  strict: (d) => ((d.sections || []).length ? `Kill switch on for ${d.sections.join(", ")}` : "Kill switch off for every rule"),
  strict_closed: (d) => `${d.section}: kill switch closed, connections are refused${d.via ? " (the rule it sends through has no server of its own)" : ""}`,
  strict_open: (d) => `${d.section}: kill switch open again`,
  strict_guard: (d) => (d.restored ? "Kill switch: the block list in the firewall was gone or changed and was put back"
    : d.nft === false ? "Kill switch: the firewall refused the block list"
    : d.dns ? "Kill switch: its sites are blocked on the router while podkop is down" : "Kill switch: podkop is up, the router's block is lifted"),
  pinned: (d) => `${d.section}: pinned ${serverName(d.section, d.server)}`,
  pin_cleared: (d) => `${d.section}: back to automatic`,
  pin_restored: (d) => `${d.section}: pin ${serverName(d.section, d.server)} set again`,
  pin_dropped: (d) => `${d.section}: pin removed, ${d.reason}`,
  safe_mode: (d) => `Safe mode: plain podkop without the agent's additions (${d.reason || ""})${d.trial ? "; kept only if it helps" : ""}`,
  safe_mode_confirmed: () => "Safe mode stays: the protected rules work with plain podkop",
  safe_mode_off: (d) => `Safe mode off: ${d.reason || ""}`,
  protected: (d) => ((d.sections || []).length ? `Protected: ${d.sections.join(", ")}` : "No rule is protected"),
  protect_refused: (d) => `A change of a protected rule (${(d.sections || []).join(", ")}) by the agent was refused`,
  group_stuck: (d) => `${d.section}: sing-box kept ${serverName(d.section, d.server)}, which does not answer, although another server did; podkop was restarted`,
  dns_guard: (d) => (d.on ? "Devices' own DNS is closed: plain DNS goes to the router, DNS over TLS and the known DNS over HTTPS resolvers are refused" : "Devices may use their own DNS again"),
  sentinel_restart: () => "podkop-agent's daemon stood still and was restarted by podkop-sentinel",
  agent_stuck: () => "podkop-agent's watchdog on the router stands still: no restart of podkop, no self-heal, no kill switch updates (restart it: /etc/init.d/podkop-agent restart)",
  agent_ok: () => "podkop-agent's watchdog runs again",
  fds_high: (d) => `sing-box holds ${d.open} of ${d.limit} open files: when they run out, DNS stops for the whole network (restart podkop if it keeps climbing)`,
  fds_ok: (d) => `sing-box's open files are back to ${d.open}`,
  agent_started: (d) => `podkop-agent ${d.version} started`,
  agent_upgraded: (d) => `podkop-agent updated to ${d.version} from the manager`,
  agent_upgrade_failed: (d) => `Agent update failed: ${d.message}`,
  service: (d) => `podkop ${d.action}`,
  probe_started: () => "Probe started",
  probe_done: (d) => (d.exit === 0 ? "Probe finished" : `Probe failed (exit ${d.exit})`),
  probe_apply_failed: (d) => `Probe result not applied: ${d.message}`,
  probe_not_started: (d) => `Nightly probe not started: ${d.message}`,
  auto_rule_empty: (d) => `${d.section}: no server matched after the probe, the rule keeps its last servers`,
  keys_sync_failed: (d) => `A provider's new servers were not applied: ${d.message}`,
  usage_threshold: (d) => `${d.key} used ${Math.round(d.pct)}% of today's traffic${d.action === "avoid" ? ", rules move to other keys" : ""}`,
  usage_move_failed: (d) => `Rules not moved for the traffic limit: ${d.message}`,
  group_down: (d) => `${d.section}: none of its servers answers${(d.borrowed || []).length ? `, borrowed ${plural(d.borrowed.length, "working server")} of other rules` : ", nothing to borrow"}`,
  group_recovered: (d) => `${d.section}: its own servers answer again${(d.servers || []).length ? ", borrowed servers removed" : ""}`,
  heal_links: (d) => `${d.section}: got ${plural((d.servers || []).length, "server")} of earlier versions while it is down`,
  heal_links_failed: (d) => `${d.section}: servers of earlier versions not lent: ${d.message}`,
  heal_failed: (d) => `Self-heal could not reload sing-box: ${d.reason}`,
  heal_probe_failed: (d) => `Self-heal probe failed: ${d.message}`,
  heal_no_probe: (d) => `${d.section}: ${d.message}, so self-heal can't find new servers`,
  heal_off: (d) => ((d.sections || []).includes("*") ? "Self-heal switched off" : (d.sections || []).length ? `Self-heal off for ${d.sections.join(", ")}` : "Self-heal on for every rule"),
  stale_probe_not_used: (d) => d.message,
  scheduled: (d) => `Change #${d.version} scheduled for ${longWhen(d.due)}${d.note ? `: ${d.note}` : ""}`,
  schedule_cancelled: (d) => (d.to_draft ? `Scheduled change #${d.version} put back into the draft` : `Scheduled change #${d.version} cancelled`),
  schedule_failed: (d) => `Scheduled change #${d.version} not applied: ${d.message}`,
};
export const listsFrom = (src) => ({ manager: "the manager's copy", router: "the router's copy" })[src] || `a download from ${src}`;
export const LISTS_WHY = { failed: "GitHub or DNS did not answer", partial: "some lists failed", hung: "the update hung" };

export const EVENT_DOT = {
  applied: "ok", podkop_up: "ok", reverted: "bad", revert_failed: "bad", apply_interrupted: "bad", podkop_down: "bad", recovery_failed: "bad",
  recovery_gave_up: "bad", change_not_applied: "bad", probe_failed: "bad", router_offline: "bad", router_online: "ok", clash_api_silent: "bad", group_stuck: "warn", agent_stuck: "bad", agent_ok: "ok", fds_high: "bad", fds_ok: "ok", safe_mode: "bad", safe_mode_confirmed: "warn", safe_mode_off: "ok", protect_refused: "bad", sentinel_restart: "warn", vpn_down: "bad", vpn_up: "ok", settings_on: "ok", settings_failed: "bad", vpn_restart: "warn", strict_closed: "bad", strict_open: "ok", probe_apply_failed: "bad", probe_not_started: "bad", keys_sync_failed: "bad", recovered: "warn", pin_dropped: "warn",
  auto_rule_empty: "warn", usage_threshold: "warn", usage_move_failed: "bad",
  group_down: "bad", group_recovered: "ok", heal_links: "warn", heal_links_failed: "bad", heal_failed: "bad",
  heal_probe_failed: "bad", heal_no_probe: "warn", stale_probe_not_used: "warn",
  agent_upgraded: "ok", agent_upgrade_failed: "bad", scheduled: "accent", schedule_failed: "bad",
  pinned: "accent", pin_cleared: "accent", pin_restored: "accent",
  server_down: "bad", server_up: "ok", server_switched: "warn", server_switch_ended: "accent", server_bad: "warn", group_degraded: "warn", server_not_moved: "warn",
  lists_restored: "warn", podkop_restart_sites: "warn", podkop_restart_failed: "bad",
};

export function serverName(section, tag) {
  const rt = S.routers[S.rid];
  return (rt && rt.names && rt.names[tag]) || tag;
}

// an event this page has no words for: its name and its plain fields, not raw JSON
const plainEvent = (type, d) => {
  const parts = Object.entries(d || {}).filter(([, v]) => v !== null && v !== "" && (typeof v !== "object" || Array.isArray(v)))
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${Array.isArray(v) ? v.join(", ") : v}`);
  const name = type.replace(/_/g, " ");
  return name.charAt(0).toUpperCase() + name.slice(1) + (parts.length ? ` (${parts.join("; ")})` : "");
};
export const eventText = (type, d) => (EVENT_TEXT[type] ? EVENT_TEXT[type](d || {}) : plainEvent(type, d));
