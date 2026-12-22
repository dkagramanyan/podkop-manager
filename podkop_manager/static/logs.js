// logs.js: part of podkop-manager's web interface (see app.js)

import { pageHead, renders, seg } from "./shell.js";
import { S } from "./state.js";
import { api, h, hhmm, icon, longWhen, modal, plural, put, sameDay, toast } from "./ui.js";

// --- logs: the problems of a time, and its lines ------------------------------------------------------

const RANGES = [["1", "Last hour"], ["24", "24 hours"], ["168", "7 days"], ["custom", "Custom"]];      // hours
const SOURCES = [["", "All sources"], ["podkop", "podkop"], ["sing-box", "sing-box"], ["engine", "engine"], ["agent", "agent"], ["vpn", "VPN"]];
const LEVELS = { all: ["debug", "info", "warn", "error"], warn: ["warn", "error"], error: ["error"] };
const LEVEL_NAMES = { error: "Error", warn: "Warning" };
const FIX = { vpn: ["vpn", "Open VPN"], usage: ["usage", "Open Keys and usage"], rules: ["rules", "Open Rules"] };
const LIMIT = 5000;           // lines asked for, and rows kept
const MERGE = 300;            // a repeated line within so many seconds of its row's first line is counted there

const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hourCycle: "h23" });
const secs = (v) => (v ? new Date(v).getTime() / 1000 : null);
// a datetime-local value of this browser's clock
const localValue = (t) => { const d = new Date(t * 1000); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };

const midText = (t) => longWhen(t).replace(/^(Today|Yesterday)/, (x) => x.toLowerCase());

// "today 00:06 – 00:21"
function between(a, b) {
  const x = new Date(a * 1000), y = new Date(b * 1000);
  if (sameDay(x, y)) return midText(a) + (hhmm(x) === hhmm(y) ? "" : ` – ${hhmm(y)}`);
  return `${midText(a)} – ${midText(b)}`;
}

// the router's own time of a line, when its clock or time zone is another one
function routerClock(r) {
  if (!r.t || !r.time) return null;
  const d = new Date(r.t * 1000), [hh, mm, ss] = r.time.split(":").map(Number);
  const off = Math.abs((d.getHours() - hh) * 3600 + (d.getMinutes() - mm) * 60 + d.getSeconds() - ss);
  return Math.min(off, 86400 - off) > 60 ? `the router's clock: ${r.time}` : null;
}

// lines with the same key are the same message: ids, durations and numbers aside. Warnings keep their
// numbers ("switched from main-4-out to main-1-out" and back are two), errors those of the server and the destination
function key(r) {
  if (r.short) return [r.source, r.level, r.short.what, r.short.via, String(r.short.why).replace(/\d+/g, "#")].join("|");
  const keep = r.level === "error" ? /(outbound\/[^\s[]+\[[^\]]*\]|(?:connection to |destination=|outbound=)\S+)|\d+/g : /()\d+/g;
  const m = plainText(r);
  return `${r.source}|${r.level}|${r.level === "warn" ? m : m.replace(keep, (x, kept) => kept || "#")}`;
}
const plainText = (r) => String(r.msg || "").replace(/^\[\d+ [\d.hms]+\] /, "");       // (without sing-box's connection id)

// the whole page (the report's moment is the only thing asked in a dialog)
export async function viewLogs(main, id) {
  // pick: the problem whose lines are shown {key, title, from, to: the time (no end: it goes on), when: its own time, level: the level to go back to}
  // buffer: the router's own log, read once {t, rows}, instead of the stored lines
  const f = { range: "24", from: "", to: "", q: "", pick: null, source: "", level: "all", noise: false, follow: true, buffer: null };
  const since = () => (f.range === "custom" ? secs(f.from) : Date.now() / 1000 - f.range * 3600);
  const until = () => (f.range === "custom" ? secs(f.to) : null);
  const linesUntil = () => (f.pick && f.pick.to) || until();
  const levels = () => [...LEVELS[f.level], ...(f.noise ? ["noise"] : [])];

  // --- problems ---

  const problems = h("div", { class: "problems" }, h("p", { class: "empty" }, "Looking for problems…"));
  const problemCount = h("span", { class: "small muted" });
  let found = null, askedProblems = 0, loadedAt = 0, soon = null, again = null, hovered = null, all = false;
  const wide = new Set(), opened = new Set();      // the problems whose sites are all shown; the past ones that are open

  const isNow = (p) => p.active && !until();
  const isFull = (p) => isNow(p) || (!!p.still && !until());       // (a VPN that is still off, also when nobody opens its sites)
  const top = () => Math.max(5, found.problems.filter(isFull).length);       // shown without "Show all": also every one that goes on

  const problemEl = (p, i) => {
    const k = p.key, names = Object.keys(p.names), shown = wide.has(k) ? names : names.slice(0, 3);
    const rest = names.length - shown.length;
    const now = isNow(p), full = isFull(p), open = full || opened.has(k);
    const [section, label] = FIX[p.page] || [];
    const worst = p.worst_hour && p.last - p.first > 7200 ? `, busiest hour ${midText(p.worst_hour.t)} (${p.worst_hour.count})` : "";
    const times = p.count === 1 ? "Once" : `${p.count} times`, when = between(p.first, p.last);
    const title = [h("strong", {}, p.title), " ", now ? h("span", { class: "tag bad" }, "now") : until() ? null      // (a time that is over: all of it is past)
      // (null: of another VPN it is not known)
      : h("span", { class: "tag past" }, p.still || p.still === null ? "no new errors" : "past")];
    const dot = h("span", { class: `dot ${full ? "bad" : "gray"}` });
    return h("li", { hidden: i >= top() && !all },
      // one that is over is one line, a button that opens the rest
      full ? null : h("button", { type: "button", class: "problem-line", "aria-expanded": String(open), "data-at": `open ${k}`,
        onclick: () => { if (!opened.delete(k)) opened.add(k); drawProblems(); } },
      dot, h("span", {}, title), open ? null : h("span", { class: "small muted when" }, `${times}, ${when}`), icon("down", 14)),
      open ? h("div", { class: "problem" }, full ? dot : null, h("div", { class: "col grow" },
        full ? h("div", {}, title) : null,
        p.detail ? h("span", { class: "small" }, p.detail) : null,
        h("span", { class: "small muted" }, `${times}${p.udp ? ` (${p.udp} of them UDP)` : ""}, ${when}${worst}`,
          names.length ? `. ${names.length === 1 ? "Site" : "Sites"}: ${shown.join(", ")}` : null,
          rest ? [" ", h("button", { type: "button", class: "link-btn", "data-at": `names ${k}`, onclick: () => { wide.add(k); drawProblems(); } },
            // (the server names ten at most)
            `and ${names.length >= 10 ? "at least " : ""}${rest} more`)] : null)),
      h("div", { class: "row" },
        h("button", { type: "button", class: "btn sm", "data-at": `lines ${k}`, "aria-label": `Show lines: ${p.title}`, onclick: () => pickProblem(p) }, "Show lines"),
        section ? h("a", { class: "btn sm", "data-at": `fix ${k}`, href: `#/r/${id}/${section}${section === "rules" && p.rule ? `/${p.rule}` : ""}` }, label) : null)) : null);
  };

  function drawProblems() {
    const at = problems.contains(document.activeElement) ? document.activeElement.dataset.at : null;
    const list = found.problems.sort((a, b) => isFull(b) - isFull(a)), now = list.filter(isNow).length;
    const moves = Object.entries(found.switches || {});
    problemCount.textContent = !list.length ? "" : `${list.length} in this time${now ? `, ${now} now` : ""}`;
    put(problems,
      list.length ? h("ul", {}, list.map(problemEl)) : h("p", { class: "no-problems" }, icon("check", 16, { stroke: "var(--ok-dot)", width: 2 }), "No problems in this time"),
      list.length > top() ? h("div", { class: "problems-more" }, h("button", { type: "button", class: "link-btn", "data-at": "all", "aria-expanded": String(all),
        onclick: () => { all = !all; drawProblems(); } }, all ? `Show the first ${top()}` : `Show all ${list.length}`)) : null,
      moves.length ? h("p", { class: "problems-more xs muted" }, "Automatic server changes (URLTest): ",
        moves.map(([rule, n]) => `${rule} ${n === 1 ? "once" : `${n} times`}`).join(", ")) : null);
    if (at) {
      const find = (v) => [...problems.querySelectorAll("[data-at]")].find((x) => x.dataset.at === v);
      // (it is over now, and folded; or in full, and the button is gone)
      const el = find(at) || find(at.replace(/^\w+/, "open")) || find(at.replace(/^\w+/, "lines"));
      if (el) el.focus({ preventScroll: true });
    }
  }

  // quiet: a reload that nobody asked for. When it fails the problems shown stay. A button that is pressed is
  // not replaced (the click would be lost), one under the pointer not for some seconds (a phone's stays "hovered")
  const loadProblems = async (quiet) => {
    const mine = ++askedProblems;
    loadedAt = Date.now();
    clearTimeout(soon); clearTimeout(again); clearTimeout(hovered); soon = null;
    if (!quiet) problems.classList.add("stale");
    const qs = new URLSearchParams();
    qs.set("since", String(since() || 0));       // (without a start the server takes a day)
    if (until()) qs.set("until", String(until()));
    let data;
    try { data = await api("GET", `/api/routers/${id}/logs/problems?${qs}`); } catch (e) {
      if (mine !== askedProblems || left) return;
      if (quiet && found && !problems.classList.contains("stale")) { again = setTimeout(() => loadProblems(true), 60000); return; }
      problems.classList.remove("stale");
      problemCount.textContent = "";
      put(problems, failed("The problems could not be loaded", e, () => loadProblems()));
      return;
    }
    if (mine !== askedProblems || left) return;       // a slower, older answer must not replace a newer one
    const draw = () => {
      if (problems.querySelector("button:active, a:active") || (quiet && Date.now() - loadedAt < 10000
        && problems.querySelector("button:not(.problem-line):hover, a:hover"))) { hovered = setTimeout(draw, 1500); return; }
      found = data;
      problems.classList.remove("stale");
      drawProblems();
    };
    draw();
    // "now" ends by itself when no new line comes, and a VPN comes back
    if (!until() && data.problems.some((p) => p.active || p.still)) again = setTimeout(() => loadProblems(true), 60000);
  };
  // new warnings and errors came: at most one reload in 30 seconds
  const problemsSoon = () => { if (!soon) soon = setTimeout(() => loadProblems(true), Math.max(0, loadedAt + 30000 - Date.now())); };

  const failed = (text, e, retry) => h("div", { class: "empty stack", style: "gap: 8px" }, h("p", { class: "bad-text" }, text), h("p", { class: "small" }, e.message),
    h("div", { class: "row" }, h("button", { type: "button", class: "btn sm", onclick: retry }, "Try again")));

  const pickProblem = (p) => {
    f.pick = { key: p.key, title: p.title, from: found.since, to: p.active ? null : p.last, when: between(p.first, p.last), level: f.pick ? f.pick.level : f.level };
    Object.assign(f, { q: "", source: "", level: "warn", buffer: null });
    drawTools(); load();
    linesCard.scrollIntoView({ block: "start" });
    box.focus({ preventScroll: true });
  };

  // --- lines ---

  const lines = h("div", { class: "loglines" }, h("p", { class: "empty" }, "Loading the lines…"));
  const box = h("div", { class: "logbox", tabindex: "-1" }, lines);
  const footNote = h("span"), liveText = h("span"), live = h("span", { class: "live" }, h("span", { class: "dot sm" }), liveText);
  const newer = h("button", { type: "button", class: "link-btn", hidden: true, onclick: () => {
    document.getSelection().removeAllRanges();
    if (missed) load(); else toEnd();
  } });
  let asked = 0, left = false;
  let waiting = [], flushing = null, loading = false;      // live lines are drawn together, ten times a second, and after a load
  let cut = false;             // the first LIMIT lines from a start on: newer ones do not follow the last of them
  let broken = false;          // the stored lines could not be loaded
  let missed = false;          // lines were stored that did not come live
  let unseen = 0;              // new rows below, while the user reads
  let rows = new Map(), last = null, day = "";        // key: its newest row; the row at the end; the end's date

  // (the server says of each line which problem it belongs to. A problem has as many lines as its count, except failed DNS
  // lookups: sing-box writes one line for several of them, "15 more exchanges failed in 10s")
  const matches = (r) => (!f.source || r.source === f.source) && levels().includes(r.level)
    && (!f.pick || r.problem === f.pick.key) && (!f.q || r.line.toLowerCase().includes(f.q.toLowerCase()));
  const isOpen = (el) => el.firstChild.getAttribute("aria-expanded") === "true";
  const atEnd = () => box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  // a new line must not move what is being read
  const reading = () => {
    const sel = document.getSelection();
    return !f.follow || !atEnd() || !!lines.querySelector("[aria-expanded=true]") || (!sel.isCollapsed && lines.contains(sel.anchorNode));
  };

  const says = ({ what, via, why }) => [h("b", {}, what), via === "direct" ? " directly" : via ? ` via ${via}` : "", why ? `: ${why}` : ""];
  const rowEl = (g) => {
    const r = g.first, name = LEVEL_NAMES[r.level];
    g.time = h("span", { class: "when" });
    g.count = h("span", { class: "pill", hidden: true });
    g.el = h("div", { class: `logline ${name ? r.level : ""}` },
      h("div", { class: "loghead", role: "button", tabindex: "-1", "aria-expanded": "false" },
        g.time,
        h("span", { class: "mark", title: name || r.level }, name ? icon(r.level, 15) : null, h("span", { class: "sr" }, name || r.level)),
        h("span", { class: "from" }, r.source || "–"),
        h("span", { class: "says" }, r.short ? says(r.short) : plainText(r)), g.count));
    g.el.group = g;
    return g.el;
  };
  // a row's time and count, changed in place: an open row, a selection and the focus stay
  const count = (g) => {
    const a = g.first.t ? clock(g.first.t) : g.first.time, b = g.last.t ? clock(g.last.t) : g.last.time;
    g.time.textContent = a === b ? a : `${a} – ${b}`;
    const other = routerClock(g.last);
    if (other) g.time.title = other;
    g.count.hidden = g.n < 2;
    g.count.textContent = `×${g.n}`;
    g.count.title = `${g.n} lines like this one`;
    // ("no DNS answer (4 more failed in 10s)": that was the first line's number)
    // (cut from the text in place: what is selected in it stays selected)
    const more = g.n === 2 && g.first.short && / \(\d+ more [^)]*\)$/.exec(g.first.short.why || "");
    if (more) { const why = g.el.querySelector(".says").lastChild; why.deleteData(why.length - more[0].length, more[0].length); }
  };
  // the line's row: an error goes into the row of the same error, also when other lines came in
  // between; any other line only into the last row
  const add = (r, into) => {
    const k = key(r), old = rows.get(k);
    if (old && r.t - old.first.t <= MERGE && (r.level === "error" || old === last)) {
      old.n += 1; old.last = r; count(old);
      return false;
    }
    const d = r.t ? new Date(r.t * 1000).toDateString() : day;
    if (d !== day) {
      day = d;
      into.append(h("div", { class: "logday" }, new Date(r.t * 1000).toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" })));
    }
    last = { key: k, n: 1, first: r, last: r };
    rows.set(k, last);
    into.append(rowEl(last)); count(last);
    return true;
  };

  const drawFoot = () => {
    footNote.textContent = cut ? `The first ${LIMIT} lines of this time. Choose an end, or search, to see later ones.`
      : box.dataset.full ? `The newest ${LIMIT} lines of this time. Search, or choose a shorter time, to see earlier ones.`
        : "Newest at the bottom. Click a line to see all of it.";
    const on = !f.buffer && !linesUntil() && !cut;
    newer.hidden = !!f.buffer || !(missed || unseen);
    newer.textContent = missed ? "Show new lines" : `${plural(unseen, "new line")} below`;
    live.hidden = !on || !newer.hidden;
    const follows = S.live && !reading();
    live.classList.toggle("on", !!follows);
    liveText.textContent = !S.live ? "reconnecting" : follows ? "live" : "paused while you read";
    if (S.live && !f.follow) liveText.textContent = "not following";
  };
  const toEnd = () => {
    for (const el of lines.querySelectorAll(".logline")) if (isOpen(el)) toggle(el);
    box.scrollTop = box.scrollHeight; unseen = 0;
    drawFoot();
  };
  // one row can be reached with Tab, the others with the arrow keys
  const tabStop = (head) => {
    const old = lines.querySelector(".loghead[tabindex='0']");
    if (old) old.setAttribute("tabindex", "-1");
    if (head) head.setAttribute("tabindex", "0");
  };

  const fill = (list) => {
    rows = new Map(); last = null; day = ""; unseen = 0; missed = false;
    const all = document.createDocumentFragment();
    // (lines read later from the router's own log have an earlier time)
    for (const r of list.sort((a, b) => a.t - b.t)) add(r, all);
    put(lines, list.length ? all : h("p", { class: "empty" }, f.pick || f.q || f.source || f.level !== "all" ? "No line matches these filters."
      : f.buffer ? "The router's log is empty." : `No lines in this time.${linesUntil() ? "" : " New lines arrive while the router is connected."}`));
    if (last) tabStop(last.el.firstChild);
    toEnd();
  };
  const query = () => {
    const qs = new URLSearchParams({ q: f.q, problem: f.pick ? f.pick.key : "", source: f.source, level: levels().join(",") });
    const start = f.pick ? f.pick.from : since();
    if (start) qs.set("since", String(start));
    // (without an end the server gives the first lines from the start on, not the newest: an end after
    // now, a day later in case this browser's clock is behind)
    const end = linesUntil() || (f.range === "custom" ? null : Date.now() / 1000 + 86400);
    if (end) qs.set("until", String(end));
    return qs;
  };
  const load = async () => {
    const mine = ++asked;
    loading = true;
    box.classList.add("stale");
    const qs = query();
    qs.set("limit", String(LIMIT));
    let list, error = null;
    try { list = f.buffer ? f.buffer.rows.filter(matches) : await api("GET", `/api/routers/${id}/logs?${qs}`); } catch (e) { error = e; }
    if (mine !== asked || left) return;             // a slower, older answer must not replace a newer one
    loading = false;
    box.classList.remove("stale");
    broken = !!error;
    if (error) { put(lines, failed("The lines could not be loaded", error, () => load())); return; }
    const full = !f.buffer && list.length === LIMIT;
    cut = full && qs.has("since") && !qs.has("until");
    box.dataset.full = full ? "1" : "";
    fill(list);
    // (some came live and with the answer: each line of the answer stands for one of them)
    const stored = new Map();
    for (const r of list) if (waiting.length && r.t > waiting[0].t - 5) stored.set(r.line, (stored.get(r.line) || 0) + 1);
    waiting = waiting.filter((m) => { const n = stored.get(m.line); if (n) stored.set(m.line, n - 1); return !n; });
    drawWaiting();
  };
  // stored meanwhile without coming live: shown at once, or offered while the user reads
  const refill = () => {
    if (f.buffer) return;
    if (reading()) { missed = true; drawFoot(); } else load();
  };
  const drawWaiting = () => {
    flushing = null;
    if (loading) return;
    const came = f.buffer || linesUntil() || cut || broken ? [] : waiting.filter(matches);
    waiting = [];
    if (!came.length) return;
    const held = reading();
    const empty = lines.querySelector(".empty");
    if (empty) empty.remove();
    for (const m of came) if (add(m, lines) && held) unseen += 1;
    while (lines.childElementCount > (held ? 2 * LIMIT : LIMIT)) {
      const el = lines.children[1].group ? lines.children[1] : lines.children[0];       // (the first is a date)
      if (el.group && rows.get(el.group.key) === el.group) rows.delete(el.group.key);
      el.remove();
    }
    if (!lines.querySelector(".loghead[tabindex='0']")) tabStop(last.el.firstChild);
    if (!held) box.scrollTop = box.scrollHeight;
    drawFoot();
  };

  const toggle = (el) => {
    const g = el.group, head = el.firstChild, open = !isOpen(el);
    head.setAttribute("aria-expanded", String(open));
    if (open) {
      const r = g.last, pre = h("pre", {}, r.line);
      el.append(h("div", { class: "logfull" }, pre, h("div", { class: "row" },
        h("button", { type: "button", class: "btn xs", onclick: async () => {
          try { await navigator.clipboard.writeText(r.line); toast("Line copied"); } catch { document.getSelection().selectAllChildren(pre); toast("The line is selected: copy it", true); }
        } }, "Copy"),
        h("span", { class: "xs muted" }, [g.n > 1 ? `The newest of ${g.n} lines like it` : null, routerClock(r)].filter(Boolean).join(", ")))));
      el.lastChild.scrollIntoView({ block: "nearest" });
    } else el.lastChild.remove();
    drawFoot();
  };
  lines.addEventListener("click", (e) => {
    const head = e.target.closest(".loghead");
    if (!head || !document.getSelection().isCollapsed) return;       // (text of the row was selected with the mouse)
    tabStop(head); toggle(head.parentNode);
  });
  lines.addEventListener("keydown", (e) => {
    const head = e.target.closest(".loghead");
    if (!head) return;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(head.parentNode); return; }
    const heads = [...lines.querySelectorAll(".loghead")], i = heads.indexOf(head);
    const to = { ArrowUp: heads[i - 1], ArrowDown: heads[i + 1], Home: heads[0], End: heads[heads.length - 1] }[e.key];
    if (to) { e.preventDefault(); tabStop(to); to.focus(); }
  });
  box.addEventListener("scroll", () => {
    if (atEnd()) unseen = 0;
    drawFoot();
  });

  // --- the time and the filters ---

  // a segmented control drawn again keeps the focus
  const segIn = (slot, ...args) => {
    const had = slot.contains(document.activeElement);
    put(slot, seg(...args));
    if (had) slot.querySelector("[aria-pressed=true]").focus();
  };
  const moment = (name, label, title) => h("span", { class: "moment" }, h("label", { for: `log-${name}`, class: "xs muted" }, label),
    h("input", { type: "datetime-local", class: "input sm", id: `log-${name}`, title, onchange: (e) => { f[name] = e.target.value; setTime(); } }));
  const rangeSlot = h("div"), custom = h("div", { class: "row" }, moment("from", "From"), moment("to", "to", "Empty: until now"),
    h("span", { class: "xs bad-text" }, "The end is before the start"));
  const drawTime = () => {
    segIn(rangeSlot, RANGES, f.range, (v) => {
      if (v === "custom" && !f.from) f.from = localValue(since());
      f.range = v; setTime();
    }, { label: "Time" });
    custom.hidden = f.range !== "custom";
    for (const name of ["from", "to"]) custom.querySelector(`#log-${name}`).value = f[name];
    custom.lastChild.hidden = !(f.from && f.to && f.to <= f.from);
  };
  const unpick = () => { if (f.pick) f.level = f.pick.level; f.pick = null; };
  const setTime = () => { f.buffer = null; unpick(); drawTime(); drawTools(); load(); loadProblems(); };

  let typing;
  const search = h("input", { placeholder: "Search the lines", oninput: () => {
    f.q = search.value.trim(); f.pick = null; drawTools();
    clearTimeout(typing); typing = setTimeout(load, 300);
  } });
  const source = h("select", { class: "input sm", "aria-label": "Source", onchange: () => { f.source = source.value; load(); } },
    SOURCES.map(([v, name]) => h("option", { value: v }, name)));
  const levelSlot = h("div"), chips = h("div", { class: "log-chips" });
  const chip = (title, label, onclick) => h("span", { class: "chip" }, h("span", { class: "ellipsis" }, title),
    h("button", { type: "button", "aria-label": label, title: label, onclick: () => { onclick(); drawTools(); load(); box.focus({ preventScroll: true }); } }, icon("close", 12)));
  const drawTools = () => {
    if (search.value.trim() !== f.q) search.value = f.q;
    source.value = f.source;
    segIn(levelSlot, [["all", "All"], ["warn", "Warnings"], ["error", "Errors"]], f.level, (v) => { f.level = v; drawTools(); load(); }, { label: "Level", small: true });
    put(chips,
      f.pick ? chip(`Lines about: ${f.pick.title}${f.pick.to ? `, ${f.pick.when}` : ""}`, "Show all lines again", unpick) : null,
      f.buffer ? chip(`The router's own log, read at ${hhmm(new Date(f.buffer.t * 1000))}`, "Back to the stored lines", () => { f.buffer = null; }) : null);
    chips.hidden = !chips.firstChild;
  };

  // --- the menu ---

  const readRouter = async () => {
    const mine = ++asked;
    box.classList.add("stale");
    try {
      const list = await api("GET", `/api/routers/${id}/logs/recent?lines=500`);
      if (mine !== asked || left) return;
      // (the router's time zone is not known: its clock as it is)
      for (const r of list) r.t = r.t || Date.parse(r.line.slice(0, 24)) / 1000 || null;
      f.buffer = { t: Date.now() / 1000, rows: list };
      drawTools();
    } catch (e) { if (mine !== asked || left) return; toast(e.message, true); }
    load();
  };
  const report = () => {
    const url = `/api/routers/${id}/support-report`;
    const link = h("a", { class: "btn primary", href: url, download: "", onclick: () => setTimeout(() => m.close()) }, "Download");
    const m = modal({ title: "Support report", narrow: true, body: [
      h("p", { class: "small" }, "One text file: versions, state, settings, last changes, events and the log. Servers become host-1, host-2…; ids, keys, passwords and subscription addresses are taken out. The rules' own domains stay: read it before you send it."),
      h("div", { class: "field" }, h("label", { for: "report-at" }, "Something happened earlier? (optional)"),
        h("input", { type: "datetime-local", class: "input", id: "report-at", onchange: (e) => { link.href = url + (e.target.value ? `?at=${secs(e.target.value)}` : ""); } }),
        h("span", { class: "help" }, "Adds the stored lines from 30 minutes before to 30 minutes after"))],
    foot: [h("span"), link] });
  };
  const item = (tag, props, name, about) => h(tag, Object.assign(tag === "button" ? { type: "button" } : {}, props), h("span", {}, name), h("span", { class: "xs muted" }, about));
  const download = item("a", { href: "#", download: "", onclick: () => { download.href = `/api/routers/${id}/logs.txt?${query()}`; } },
    "Download", "The stored lines of this time and these filters, as a text file");
  const pop = h("div", { class: "pop", id: "log-menu", hidden: true }, download,
    item("button", { onclick: () => { more.focus(); report(); } }, "Support report", "State, settings and the log, without keys and passwords"),
    item("button", { onclick: readRouter }, "Read the router's log now", "The last 500 lines the router itself has in memory"));
  const more = h("button", { type: "button", class: "btn", "aria-expanded": "false", "aria-controls": "log-menu", onclick: () => showMenu(pop.hidden) }, "More", icon("down", 14));
  const showMenu = (on) => { pop.hidden = !on; more.setAttribute("aria-expanded", String(on)); };
  const menu = h("div", { class: "menu" }, more, pop);
  const outside = (e) => { if (!pop.hidden && !more.contains(e.target)) showMenu(false); };       // (also a click on one of its items)
  const escape = (e) => { if (e.key === "Escape" && !pop.hidden) { showMenu(false); more.focus(); } };
  document.addEventListener("click", outside);
  document.addEventListener("keydown", escape);

  // --- the page ---

  const head = pageHead("Logs", null, menu);
  head.classList.add("one-line");
  const linesCard = h("section", { class: "card clip", "aria-label": "Log lines" },
    h("div", { class: "log-tools", role: "group", "aria-label": "Log filters" },
      h("label", { class: "search" }, icon("search", 15, { width: 1.6 }), h("span", { class: "sr" }, "Search the lines"), search),
      levelSlot, source,
      h("div", { class: "row", style: "gap: 8px 16px" },
        h("label", { class: "check inline", title: "Keep the newest line in sight" }, h("input", { type: "checkbox", checked: true, onchange: (e) => {
          f.follow = e.target.checked;
          if (f.follow) toEnd(); else drawFoot();
        } }), "Follow"),
        h("label", { class: "check inline", title: "Lines where nothing is wrong: the routine of the hourly list update, of the strict guard and of the VPN's start and stop, and lookups that devices make by themselves" },
          h("input", { type: "checkbox", onchange: (e) => { f.noise = e.target.checked; load(); } }), "Unimportant lines"))),
    chips, box,
    h("div", { class: "card-foot" }, footNote, h("span", {}, newer, live)));
  put(main, h("div", { class: "page" }, head,
    h("div", { class: "row", style: "gap: 10px 16px" }, rangeSlot, custom),
    h("section", { class: "card", "aria-label": "Problems" }, h("div", { class: "card-head" }, h("h2", {}, "Problems"), problemCount), problems),
    linesCard));
  drawTime(); drawTools(); drawFoot();

  let lost = !S.live && renders > 1;       // (opened during a break; the first page of all opens while the stream connects)
  S.view = {
    onLog: (m) => {
      if (m.router_id !== id) return;
      if (LEVEL_NAMES[m.level] && !until()) problemsSoon();       // (also when the filters hide the line)
      waiting.push(m);
      if (!flushing) flushing = setTimeout(drawWaiting, 100);
    },
    onLogsFilled: (m) => { if (m.router_id === id) { loadProblems(true); refill(); } },
    // back after a break: the lines of the break came on the stream nobody heard
    onLive: () => {
      if (!S.live) lost = true; else if (lost) { lost = false; loadProblems(true); refill(); }
      drawFoot();
    },
    scroll: () => { toEnd(); return 0; },      // (a box not on the page yet cannot scroll)
    leave: () => {
      left = true;
      for (const t of [soon, again, hovered, typing, flushing]) clearTimeout(t);
      document.removeEventListener("click", outside); document.removeEventListener("keydown", escape);
    },
  };
  // the page opens with its data, or a moment later without
  await Promise.race([Promise.all([load(), loadProblems()]), new Promise((ok) => setTimeout(ok, 400))]);
}
