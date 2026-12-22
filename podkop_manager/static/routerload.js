// routerload.js: part of podkop-manager's web interface (see app.js)

import { getRouter, pageHead, seg } from "./shell.js";
import { S } from "./state.js";
import { api, duration, h, hhmm, longWhen, put, toast } from "./ui.js";
import { updateAgent } from "./agent.js";

// --- router load: CPU, memory, traffic over time ------------------------------------------------------

const RANGES = [[1, "1 h"], [6, "6 h"], [24, "24 h"], [168, "7 days"], [336, "14 days"]];
const INTERVALS = [[10, "every 10 s"], [30, "every 30 s"], [60, "every minute"], [300, "every 5 min"], [0, "off"]];

const has = (v) => v !== null && v !== undefined;
const pct = (v) => (has(v) ? `${v < 10 ? +v.toFixed(1) : Math.round(v)}%` : "–");
const mib = (v) => (has(v) ? `${Math.round(v)} MB` : "–");
const mbit = (v) => (has(v) ? `${v < 10 ? +v.toFixed(1) : Math.round(v)} Mbit/s` : "–");
const count = (v) => (has(v) ? String(Math.round(v)) : "–");
const degrees = (v) => (has(v) ? `${Math.round(v)} °C` : "–");

// each chart: one unit, up to two measures; top: the scale's end (else a round number above the highest value)
const CHARTS = [
  { title: "CPU", unit: "%", fmt: pct, top: () => 100, series: [["cpu", "all cores"], ["core", "busiest core"]] },
  { title: "What uses the CPU", unit: "%", fmt: pct, top: () => 100, series: [["singbox_cpu", "sing-box"], ["softirq", "network packets"]] },
  { title: "Memory", unit: "MB", fmt: mib, top: (d) => d.summary.max.mem_total, series: [["mem_used", "in use"], ["singbox_mem", "sing-box"]] },
  { title: "Internet line", unit: "Mbit/s", fmt: mbit, series: [["wan_down", "download"], ["wan_up", "upload"]] },
  { title: "VPN tunnel", unit: "Mbit/s", fmt: mbit, series: [["vpn_down", "download"], ["vpn_up", "upload"]] },
  { title: "Open connections", unit: "", fmt: count, series: [["connections", "connections"]] },
  { title: "Temperature", unit: "°C", fmt: degrees, series: [["temp", "hottest sensor"]] },
];

// Today 14:31, with seconds under a minute's step
const when = (t, d) => longWhen(t) + (d.step < 60 ? `:${String(new Date(t * 1000).getSeconds()).padStart(2, "0")}` : "");

function roundUp(v) {
  if (!(v > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  return [1, 2, 4, 5, 10].map((x) => x * p).find((x) => x >= v);
}

function chart(c, d) {
  const x0 = 38, x1 = 474, y0 = 120, y1 = 10;
  const rows = d.points;
  const top = (c.top && c.top(d)) || roundUp(Math.max(...c.series.map(([k]) => d.summary.max[k] || 0)));
  const X = (t) => x0 + (Math.min(1, Math.max(0, (t - d.since) / (d.until - d.since)))) * (x1 - x0);
  const Y = (v) => y0 - (Math.min(v, top) / top) * (y0 - y1);
  const color = (i) => `var(--chart-${i + 1})`;
  // a line breaks where samples are missing (the router was away)
  const path = (k) => {
    let last = null;
    return rows.map((r) => {
      if (!has(r[k])) { last = null; return ""; }
      const cmd = last === null || r.t - last > d.step * 3 ? `M${X(r.t).toFixed(1)} ${Y(r[k]).toFixed(1)}h.01` : `L${X(r.t).toFixed(1)} ${Y(r[k]).toFixed(1)}`;
      last = r.t;
      return cmd;
    }).join(" ");
  };
  const grid = [0, 0.5, 1].map((q) => `<line x1="${x0}" y1="${Y(top * q)}" x2="${x1}" y2="${Y(top * q)}" stroke="var(${q ? "--line-soft" : "--control"})"/>
    <text x="${x0 - 6}" y="${Y(top * q) + 3.5}" text-anchor="end" font-size="10.5" fill="var(--muted)">${+(top * q).toFixed(1)}</text>`).join("");
  const days = d.until - d.since > 86400 * 2;
  const ticks = [0, 1, 2, 3, 4].map((i) => {
    const at = new Date((d.since + ((d.until - d.since) * i) / 4) * 1000);
    return `<text x="${x0 + ((x1 - x0) * i) / 4}" y="136" text-anchor="${i === 0 ? "start" : i === 4 ? "end" : "middle"}" font-size="10.5" fill="var(--muted)">${
      days ? at.toLocaleDateString([], { month: "short", day: "numeric" }) : hhmm(at)}</text>`;
  }).join("");
  const t = document.createElement("template");
  t.innerHTML = `<svg viewBox="0 0 480 140" role="img" tabindex="0">${grid}${ticks}
    ${c.series.map(([k], i) => `<path d="${path(k)}" fill="none" stroke="${color(i)}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`).reverse().join("")}
    <line class="cross" y1="${y1}" y2="${y0}" stroke="var(--text-2)" hidden/></svg>`;
  const svg = t.content.firstChild;
  svg.setAttribute("aria-label", `${c.title}: ${c.series.map(([k, name]) => `${name} at most ${c.fmt(d.summary.max[k])}`).join(", ")}. Left and right arrow keys read the values.`);
  const cross = svg.querySelector(".cross");
  const tip = h("div", { class: "tip", hidden: true, role: "status" });
  let at = rows.length - 1;
  const show = (i) => {
    at = i;
    const r = rows[i];
    if (!r) return;
    cross.removeAttribute("hidden");
    cross.setAttribute("x1", X(r.t)); cross.setAttribute("x2", X(r.t));
    tip.hidden = false;
    put(tip, h("div", { class: "muted" }, when(r.t, d)), c.series.map(([k, name], n) => h("div", {},
      h("span", { class: "key", style: `background: ${color(n)}` }), h("strong", { class: "num" }, c.fmt(r[k])), ` ${name}`)));
    const right = X(r.t) > 240;
    tip.style.left = right ? "" : `${((X(r.t) + 8) / 480) * 100}%`;
    tip.style.right = right ? `${((480 - X(r.t) + 8) / 480) * 100}%` : "";
  };
  const hide = () => { tip.hidden = true; cross.setAttribute("hidden", ""); };
  svg.addEventListener("pointermove", (e) => {
    const box = svg.getBoundingClientRect();
    const x = ((e.clientX - box.left) / box.width) * 480;
    let best = 0;
    rows.forEach((r, i) => { if (Math.abs(X(r.t) - x) < Math.abs(X(rows[best].t) - x)) best = i; });
    show(best);
  });
  svg.addEventListener("pointerleave", hide);
  svg.addEventListener("focus", () => show(at));
  svg.addEventListener("blur", hide);
  svg.addEventListener("keydown", (e) => {
    const go = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (go) { e.preventDefault(); show(Math.min(rows.length - 1, Math.max(0, at + go))); }
  });
  return h("section", { class: "card pad", "aria-label": c.title },
    h("div", { class: "row", style: "justify-content: space-between" },
      h("h2", {}, c.title, c.unit ? h("span", { class: "small muted", style: "font-weight: 400" }, ` ${c.unit}`) : null),
      c.series.length > 1 ? h("div", { class: "row lchart small", style: "gap: 4px 14px" }, c.series.map(([, name], i) =>
        h("span", {}, h("span", { class: "key", style: `background: ${color(i)}` }), name))) : null),
    h("div", { class: "lchart" }, svg, tip));
}

export async function viewLoad(main, id) {
  let hours = 24, data = null, left = false, asked = 0;
  const page = h("div", { class: "page" });
  put(main, page);
  const load = async () => {
    const mine = ++asked;
    const d = await api("GET", `/api/routers/${id}/load?hours=${hours}`);
    if (mine === asked) data = d;       // (a slower, older answer must not replace a newer one)
  };
  const again = async () => {
    const grid = page.querySelector(".load-grid");
    if (grid) grid.classList.add("stale");
    try { await load(); } catch (e) { toast(e.message, true); }
    if (!left) draw();
  };

  const tiles = (d) => {
    const { avg, max, last, full, seconds } = d.summary;
    const tile = (name, value, sub) => h("div", {}, h("span", {}, name), h("span", { class: "num" }, value), h("span", { class: "xs muted", style: "font-weight: 400" }, sub));
    return h("section", { class: "card status-strip load-tiles", "aria-label": "Summary of the time range" },
      tile("CPU", `${pct(avg.cpu)} on average`, `highest ${pct(max.cpu)}, one core ${pct(max.core)}`),
      tile("CPU was full", full ? duration(full) : "never", `90% of the CPU or 95% of a core, of ${duration(seconds)} measured`),
      tile("Memory in use", `${mib(last.mem_used)} of ${mib(last.mem_total)}`, `highest ${mib(max.mem_used)}, sing-box ${mib(max.singbox_mem)}`),
      tile("Internet line", `${mbit(max.wan_down)} down`, `highest; ${mbit(max.wan_up)} up`),
      has(last.flash_free) ? tile("Flash free", `${+last.flash_free.toFixed(1)} MB`, `files in RAM (/tmp): ${mib(last.tmp_used)}`) : null);
  };

  // which programs used the CPU, when it was busiest and in the newest sample
  const programs = (d) => {
    const { busiest, last } = d.summary;
    const value = (row, n) => { const x = row.top.find(([p]) => p === n); return x ? pct(x[1]) : "–"; };
    const names = [...new Set([...busiest.top, ...last.top].map(([n]) => n))];
    return h("section", { class: "card pad", "aria-label": "Programs" }, h("h2", {}, "Programs using the CPU"),
      names.length ? h("div", { class: "scroll-x", style: "overflow-x: auto" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Program", `Busiest, ${when(busiest.t, d)}`, `Newest, ${when(last.t, d)}`].map((x) => h("th", {}, x)))),
        h("tbody", {}, names.map((n) => h("tr", {}, h("td", { class: "mono" }, n), h("td", { class: "num" }, value(busiest, n)), h("td", { class: "num" }, value(last, n)))))))
        : h("p", { class: "small muted" }, "No program used a noticeable share."),
      h("p", { class: "small muted" }, "% of the whole CPU, the five busiest programs. Programs that end within a sample are not listed."));
  };

  // the same numbers without a pointer; built when it is opened
  const numbers = (d, charts) => {
    const cols = charts.flatMap((c) => c.series.map(([k, name]) => [k, `${c.title}: ${name}`, c.fmt]));
    const body = h("div", { class: "scroll-x", style: "max-height: 420px; overflow: auto" });
    return h("details", { class: "card", style: "padding: 12px 16px", ontoggle: (e) => {
      if (e.currentTarget.open && !body.firstChild) {
        put(body, h("table", { class: "wide" }, h("thead", {}, h("tr", {}, ["Time", ...cols.map((c) => c[1])].map((x) => h("th", {}, x)))),
          h("tbody", {}, [...d.points].reverse().map((r) => h("tr", {}, h("td", { class: "nowrap" }, when(r.t, d)), cols.map(([k, , fmt]) => h("td", { class: "num nowrap" }, fmt(r[k]))))))));
      }
    } }, h("summary", {}, h("strong", {}, "Numbers")), body);
  };

  const draw = () => {
    const d = data, rt = getRouter(id);
    const open = page.querySelector("details[open]");       // being read: the next sample must not close it
    if (open && page.dataset.hours === String(hours) && d.supported) return;
    page.dataset.hours = String(hours);
    const interval = h("select", { class: "input", id: "load-every", style: "width: auto", onchange: async (e) => {
      const v = Number(e.target.value);
      try { await api("PUT", `/api/routers/${id}/load`, { interval: v }); toast(v ? "Load recording saved" : "Load recording is off"); } catch (err) { toast(err.message, true); }
      await again();
    } }, INTERVALS.map(([v, text]) => h("option", { value: String(v), selected: v === d.settings.interval }, text)));
    const charts = CHARTS.filter((c) => c.series.some(([k]) => has(d.summary.max[k])));
    put(page,
      pageHead("Router load", d.model ? `${d.model}${d.cores ? `, ${d.cores} CPU ${d.cores === 1 ? "core" : "cores"}` : ""}` : null,
        h("a", { class: "btn", href: `/api/routers/${id}/load.csv?hours=${hours}`, download: "",
          title: "Every sample of this time range as a CSV table: numbers and program names, no addresses or sites" }, "Download CSV")),
      d.supported || d.summary.samples ? h("div", { class: "row", style: "gap: 10px 16px" },
        seg(RANGES, hours, (v) => { hours = v; again(); }, { label: "Time range" }),
        h("span", { class: "row", style: "gap: 6px" }, h("label", { for: "load-every", class: "xs muted" }, "Record"), interval)) : null,
      !d.supported && rt.online ? h("section", { class: "card pad" }, h("p", { class: "small muted" }, "Needs podkop-agent 0.39.0 or newer on the router."),
        h("div", { class: "row" }, h("button", { type: "button", class: "btn", onclick: () => updateAgent(id, again) }, "Update agent"))) : null,
      d.summary.samples ? [tiles(d), h("div", { class: "load-grid" }, charts.map((c) => chart(c, d))), programs(d), numbers(d, charts),
        h("p", { class: "small muted" }, `Each sample is the average between two readings. A chart's point is the highest sample in ${duration(d.step)}. Kept for 14 days on this server; nothing is stored on the router.`)]
        : d.supported || !rt.online ? h("section", { class: "card pad" }, h("p", { class: "empty" }, !rt.online ? "The router is offline and nothing is stored for this time."
          : d.settings.interval ? `Nothing is stored for this time yet. The first sample comes after two readings (${INTERVALS.find(([v]) => v === d.settings.interval)[1]}).`
            : "Recording is off.")) : null);
  };

  await load();
  draw();
  let supported = data.supported;
  S.view = {
    // (not while a chart is being read or the interval picked: the next sample draws it)
    onLoad: (m) => { if (m.router_id === id && !page.querySelector(".lchart svg:hover, .lchart svg:focus, select:focus")) again(); },
    // the router came online or its agent was updated
    onRouter: (r) => {
      const now = (((r.status || {}).agent || {}).capabilities || []).includes("load");
      if (r.id === id && now !== supported) { supported = now; again(); }
    },
    leave: () => { left = true; },
  };
}
