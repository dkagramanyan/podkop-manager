// logs.js: part of podkop-manager's web interface (see app.js)

import { pageHead, seg } from "./shell.js";
import { S } from "./state.js";
import { api, h, hhmm, icon, put, toast } from "./ui.js";

// --- logs ------------------------------------------------------------------------------------------

export const LOG_SOURCES = [["podkop", "podkop"], ["sing-box", "sing-box"], ["engine", "engine"], ["agent", "agent"], ["vpn", "vpn"]];
export const LOG_LEVELS = { all: ["debug", "info", "warn", "error"], warn: ["warn", "error"], error: ["error"] };

export async function viewLogs(main, id) {
  // noise: lines where nothing is wrong (see _NOISE and _ROUTINE in podkop.py), hidden unless asked
  // from, to: a time range (datetime-local values) instead of the newest lines
  const f = { q: "", sources: new Set(), level: "all", noise: false, follow: true, buffer: null, from: "", to: "" };
  const secs = (v) => (v ? new Date(v).getTime() / 1000 : null);
  const levels = () => [...LOG_LEVELS[f.level], ...(f.noise ? ["noise"] : [])];
  const box = h("div", { class: "logbox", tabindex: "0", "aria-label": "Log lines" });
  const lines = h("div", { class: "loglines" });
  box.append(lines);
  const foot = h("div", { class: "card-foot" });
  const toolbar = h("div", { class: "row", role: "toolbar", "aria-label": "Log filters", style: "gap: 10px 12px" });
  // the report, with the stored lines around a moment when one is picked (something that happened earlier)
  const report = h("a", { class: "btn", href: `/api/routers/${id}/support-report`, download: "",
    title: "Versions, state, settings, last changes, events and the log as one text file. Servers become host-1, host-2…; ids, keys, passwords and subscription addresses are taken out. The rules' own domains stay: read it before sending" },
  "Support report");
  const when = h("input", { type: "datetime-local", class: "input", id: "report-at",
    title: "Something happened earlier? Pick when: the report adds the stored log lines from 30 minutes before to 30 minutes after",
    onchange: (e) => {
      const t = e.target.value ? new Date(e.target.value).getTime() / 1000 : 0;
      report.href = `/api/routers/${id}/support-report${t ? `?at=${t}` : ""}`;
    } });
  // counts from the stored warnings and errors: which server failed when (the last 24 h, or the time range)
  const summary = h("details", { class: "card", style: "padding: 12px 16px" });
  const drawSummary = (d) => {
    const hour = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
    const worstOf = (hours) => Object.entries(hours).sort((a, b) => b[1] - a[1])[0];
    const names = Object.keys(d.dns_names);
    const dns = (names.length ? `, no DNS answer for ${names.length} name${names.length > 1 ? "s" : ""} (${names.slice(0, 5).join(", ")}${names.length > 5 ? ", …" : ""})` : "")
      + (d.dns_outages ? `, the DNS server itself failed ${d.dns_outages} times` : "")
      // (an engine before the lines with names logs only this)
      + (!names.length && d.dns_provider_silent ? `, the DNS server and the provider's DNS both did not answer ${d.dns_provider_silent} times` : "");
    const dnsTitle = names.length ? `Failed lookups (a burst is counted under its last name): ${names.map((x) => `${x} ${d.dns_names[x]}`).join(", ")}`
      + (d.dns_provider_silent ? `. The provider's DNS did not answer either: ${d.dns_provider_silent} times` : "") : null;
    put(summary, h("summary", {}, h("strong", {}, "Summary"), h("span", { class: "small muted", title: dnsTitle },
      ` ${f.from || f.to ? "of the time range" : "of the last 24 hours"}: ${d.servers.reduce((n, x) => n + x.failures, 0)} server failures`
      + `${d.worst_hour ? `, most at ${hour(d.worst_hour.t)} (${d.worst_hour.failures})` : ""}${dns}`)),
    d.servers.length ? h("table", { style: "margin-top: 10px" },
      h("thead", {}, h("tr", {}, ["Server", "Failures", "Of them UDP", "Worst hour"].map((x) => h("th", {}, x)))),
      h("tbody", {}, d.servers.map((x) => {
        const w = worstOf(x.hours);
        return h("tr", {}, h("td", {}, x.name === x.tag ? x.tag : `${x.name} (${x.tag})`), h("td", { class: "num" }, String(x.failures)),
          h("td", { class: "num" }, String(x.udp)), h("td", {}, w ? `${hour(Number(w[0]))}: ${w[1]}` : ""));
      }))) : h("p", { class: "small muted" }, "No server failed."),
    Object.keys(d.switches).length ? h("p", { class: "small" }, "URLTest switches: ",
      Object.entries(d.switches).map(([r, n]) => `${r} ${n}`).join(", ")) : null);
  };
  const loadSummary = async () => {
    const qs = new URLSearchParams();
    if (f.from) qs.set("since", String(secs(f.from)));
    if (f.to) qs.set("until", String(secs(f.to)));
    try { drawSummary(await api("GET", `/api/routers/${id}/logs/summary?${qs}`)); } catch (e) { put(summary, h("summary", {}, "Summary"), h("p", { class: "small muted" }, e.message)); }
  };
  const page = h("div", { class: "page" },
    // the moment is the report's, not a filter of the lines below
    pageHead("Logs", null, h("span", { class: "report-at" },
      h("label", { for: "report-at", class: "xs muted" }, "Report with the stored log around"), when), report),
    toolbar, summary,
    h("section", { class: "card clip", "aria-label": "Log lines" }, box, foot));
  put(main, page);

  // a line and the same message repeated right after it (ids, durations, ports and numbers aside) are one row: ×N
  const today = new Date().toDateString();
  const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hourCycle: "h23" });
  const stamp = (r) => {
    if (!r.t) return r.time || "";
    const d = new Date(r.t * 1000);
    return d.toDateString() === today ? clock(r.t) : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${clock(r.t)}`;
  };
  // the router's own time of a line, when its clock or time zone is another one
  const routerTime = (r) => {
    if (!r.t || !r.time) return null;
    const d = new Date(r.t * 1000), [hh, mm, ss] = r.time.split(":").map(Number);
    const off = Math.abs((d.getHours() - hh) * 3600 + (d.getMinutes() - mm) * 60 + d.getSeconds() - ss);
    return Math.min(off, 86400 - off) > 60 ? `the router's clock: ${r.time}` : null;
  };
  // (warnings keep their numbers: "switched from main-4-out to main-1-out" and back are two lines;
  // errors keep those of the server and the destination)
  const key = (r) => {
    const m = String(r.msg || "").replace(/^\[\d+ [\d.]+m?s\] /, "");
    const keep = r.level === "error" ? /(outbound\/[^\s[]+\[[^\]]*\]|(?:connection to |destination=|outbound=)\S+)|\d+/g : /()\d+/g;
    return `${r.source}|${r.level}|${r.level === "warn" ? m : m.replace(keep, (x, kept) => kept || "#")}`;
  };
  const lineEl = (g) => {
    const r = g.last;
    const el = h("div", { class: `logline ${r.level === "error" || r.level === "warn" ? r.level : ""}` },
      h("span", { title: [g.n > 1 ? `first ${stamp(g.first)}, last ${stamp(r)}` : null, routerTime(r)].filter(Boolean).join("; ") || null }, stamp(r)),
      h("span", {}, r.source || "–"), h("span", {}, r.level),
      h("span", {}, g.n > 1 ? h("span", { class: "pill", style: "margin-right: 8px", title: `${g.n} lines like this one in a row, since ${stamp(g.first)}` }, `×${g.n}`) : null, r.msg));
    el.group = g;
    return el;
  };
  const groups = (rows) => {
    const out = [];
    for (const r of rows) {
      const last = out[out.length - 1];
      if (last && last.key === key(r)) { last.n += 1; last.last = r; } else out.push({ key: key(r), n: 1, first: r, last: r });
    }
    return out;
  };
  const matches = (r) => (!f.sources.size || f.sources.has(r.source))
    && levels().includes(r.level)
    && (!f.q || r.line.toLowerCase().includes(f.q.toLowerCase()));
  const toBottom = () => { box.scrollTop = box.scrollHeight; };

  const fill = (rows) => {
    lines.classList.toggle("dated", rows.some((r) => r.t && new Date(r.t * 1000).toDateString() !== today));
    put(lines, rows.length ? groups(rows).map(lineEl) : h("p", { class: "empty" }, f.q || f.sources.size || f.level !== "all" || f.from || f.to
      ? "No line matches these filters." : "No lines stored yet. New lines arrive while the router is connected."));
    toBottom();
  };
  const query = () => {
    const qs = new URLSearchParams({ q: f.q, source: [...f.sources].join(","), level: levels().join(",") });
    if (f.from) qs.set("since", String(secs(f.from)));
    if (f.to) qs.set("until", String(secs(f.to)));
    return qs;
  };
  let asked = 0;
  let cut = false;              // the oldest 5000 lines from a start on: newer ones do not follow the last of them
  const load = async () => {
    const mine = ++asked;       // a slower, older answer must not replace a newer one
    const qs = query();
    qs.set("limit", f.from || f.to ? "5000" : "1000");
    try {
      const rows = await api("GET", `/api/routers/${id}/logs?${qs}`);
      if (mine === asked) { cut = !!f.from && !f.to && rows.length === 5000; fill(rows); }
    } catch (e) { if (mine === asked) toast(e.message, true); }
  };

  const drawFoot = () => put(foot,
    f.buffer ? h("span", {}, `The router's own log buffer, read at ${hhmm(new Date(f.buffer * 1000))}. Filters apply to stored lines.`)
      : f.from || f.to ? h("span", {}, `Stored lines ${f.from ? `from ${f.from.replace("T", " ")}` : ""}${f.to ? ` to ${f.to.replace("T", " ")}` : " on"} (${f.from && !f.to ? "the first" : "the last"} 5000 at most)`)
        : h("span", {}, "Newest at the bottom; repeated lines in a row are shown once with ×N"),
    f.buffer ? h("button", { type: "button", class: "link-btn", onclick: () => { f.buffer = null; drawAll(); load(); } }, "Back to stored lines")
      : h("span", { class: `live${f.follow && S.live ? " on" : ""}` }, h("span", { class: "dot sm" }),
        f.follow ? (S.live ? "following" : "reconnecting") : "paused"));

  let qTimer;
  const drawTools = () => put(toolbar,
    h("label", { class: "search" }, icon("search", 15, { width: 1.6 }), h("span", { class: "sr" }, "Search logs"),
      h("input", { placeholder: "Search, e.g. main-4-out or timeout", value: f.q, disabled: !!f.buffer, oninput: (e) => {
        f.q = e.target.value.trim(); clearTimeout(qTimer); qTimer = setTimeout(load, 300);
      } })),
    h("div", { class: "row", style: "gap: 6px" },
      h("button", { type: "button", class: "toggle", "aria-pressed": String(!f.sources.size), disabled: !!f.buffer,
        onclick: () => { f.sources.clear(); drawTools(); load(); } }, "All sources"),
      LOG_SOURCES.map(([v, label]) => h("button", { type: "button", class: "toggle", "aria-pressed": String(f.sources.has(v)),
        disabled: !!f.buffer, onclick: () => {
          if (f.sources.has(v)) f.sources.delete(v); else f.sources.add(v);
          if (f.sources.size === LOG_SOURCES.length) f.sources.clear();
          drawTools(); load();
        } }, label))),
    seg([["all", "All"], ["warn", "Warnings"], ["error", "Errors"]], f.level, (v) => { f.level = v; drawTools(); load(); },
      { label: "Level", disabled: !!f.buffer }),
    // a time range of the stored lines (the browser's clock, like the times of the lines)
    h("span", { class: "row", style: "gap: 6px" },
      h("label", { for: "log-from", class: "xs muted" }, "From"),
      h("input", { type: "datetime-local", class: "input", id: "log-from", value: f.from, disabled: !!f.buffer, style: "width: auto",
        onchange: (e) => { f.from = e.target.value; drawAll(); load(); loadSummary(); } }),
      h("label", { for: "log-to", class: "xs muted" }, "to"),
      h("input", { type: "datetime-local", class: "input", id: "log-to", value: f.to, disabled: !!f.buffer, style: "width: auto",
        onchange: (e) => { f.to = e.target.value; drawAll(); load(); loadSummary(); } }),
      f.from || f.to ? h("button", { type: "button", class: "link-btn", onclick: () => { f.from = f.to = ""; drawAll(); load(); loadSummary(); } }, "Newest") : null),
    h("label", { class: "check inline", title: "Lines where nothing is wrong: failed reverse lookups (in-addr.arpa) that devices ask by themselves, errors of a VPN rule while its tunnel is down, and the routine of the hourly list update, the strict guard and the VPN's start and stop. Download leaves them out too, unless this is on" },
      h("input", { type: "checkbox", checked: f.noise, disabled: !!f.buffer, onchange: (e) => { f.noise = e.target.checked; load(); } }),
      "Show unimportant lines"),
    h("div", { class: "row", style: "margin-left: auto; gap: 12px" },
      h("label", { class: "check inline" }, h("input", { type: "checkbox", checked: f.follow, onchange: (e) => {
        f.follow = e.target.checked; drawFoot(); if (f.follow) toBottom();
      } }), "Follow live"),
      h("a", { class: "btn sm", href: `/api/routers/${id}/logs.txt?${query()}`, download: "",
        onclick: (e) => { e.currentTarget.href = `/api/routers/${id}/logs.txt?${query()}`; }, title: "The stored lines these filters show (and the time range), up to 20000, as a text file; its first line has the router's name and address" },
        "Download"),
      h("button", { type: "button", class: "btn sm", onclick: async (e) => {
        const b = e.currentTarget; b.disabled = true;
        try {
          const rows = await api("GET", `/api/routers/${id}/logs/recent?lines=500`);
          f.buffer = Date.now() / 1000; drawAll(); fill(rows);
        } catch (err) { toast(err.message, true); }
        b.disabled = false;
      } }, "Load router buffer")));
  const drawAll = () => { drawTools(); drawFoot(); };

  drawAll();
  loadSummary();
  await load();
  S.view = {
    onLog: (m) => {
      if (m.router_id !== id || f.buffer || f.to || cut || !matches(m)) return;
      if (lines.firstChild && lines.firstChild.classList.contains("empty")) lines.firstChild.remove();
      const last = lines.lastChild && lines.lastChild.group;
      if (last && last.key === key(m)) {          // the same message again: its row counts it
        last.n += 1; last.last = m;
        lines.lastChild.replaceWith(lineEl(last));
        if (f.follow) toBottom();
        return;
      }
      lines.append(lineEl(groups([m])[0]));
      if (lines.childNodes.length > 3000) lines.firstChild.remove();
      if (f.follow) toBottom();
    },
    onLive: drawFoot,
  };
}
