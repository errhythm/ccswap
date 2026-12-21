"use strict";
// Page for the ccswap menu bar popover. All user strings go through textContent.
// The logos in logos/ are the providers' own marks, used only to identify the service.
(function () {
  // The DOM turns a null child into the text "null"; conditional children are
  // written as `cond ? el : null` throughout, so drop them at the source.
  for (const proto of [Element.prototype, DocumentFragment.prototype]) {
    for (const m of ["append", "prepend", "replaceChildren"]) {
      const orig = proto[m];
      proto[m] = function (...kids) { return orig.apply(this, kids.filter((k) => k != null)); };
    }
  }
  const COLORS = { claude: "#D97757", codex: "#6C74FF", agy: "#7FA8FF", "opencode-ultra": "#9a9aa6" }; // taken from each official logo
  const LOGOS = { claude: "logos/claude.svg", codex: "logos/codex.png", agy: "logos/antigravity.svg",
    "opencode-ultra": "logos/opencode.svg" }; // sources: docs/provider-logos.md
  const DARK_LOGOS = { "opencode-ultra": "logos/opencode-dark.svg" }; // a filled tile, so it needs a dark-mode file
  const TITLE_PCT = ["off", "5h", "7d", "both"];
  const REFRESH = [15, 30, 60, 120, 300, 600];
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  let data = null;
  let tab = "overview"; // "overview" | "settings" | provider id
  let pending = null; // {key}: switch awaiting a second click
  let tokenOpen = false; // the add-token form, opened from the Add menu
  let addOpen = false; // the Add menu on the Other accounts card
  const chosen = {}; // provider id -> strategy picked on its Switch card
  let note = null; // {text, until}: reply note (restart hint, errors)
  let dirty = false;

  const post = (msg) => window.webkit.messageHandlers.ccswap.postMessage(msg);
  // Mark an account action busy until it replies, and let that frame reach the screen
  // before posting (actions that stay on the app's main thread hold it until they finish).
  let busy = null; // key of the action awaiting its reply
  let busyTimer = 0;
  const keyOf = (m) => [m.action, m.provider, m.number, m.strategy].filter((x) => x != null).join(":");
  const BUSY_TEXT = { switch: "Switching…", rotate: "Switching…", addLogin: "Adding…", addToken: "Adding…",
    remove: "Removing…", toggleDisabled: "Saving…", refreshCreds: "Refreshing…", restartEngine: "Restarting…", toggleAuto: "Saving…", upgrade: "Updating…" };
  const checking = () => !!(data && data.providers.some((p) => p.refreshing));
  function act(msg) {
    if (busy) return;
    busy = keyOf(msg);
    clearTimeout(busyTimer);
    busyTimer = setTimeout(() => { busy = null; draw(); }, 60000); // never strand the page if no reply comes
    draw();
    requestAnimationFrame(() => requestAnimationFrame(() => post(msg)));
  }
  // A button for an account action: shows a spinner and its busy label while that action runs,
  // and is disabled while any other one does.
  function actBtn(text, msg, cls = "btn") {
    const mine = busy === keyOf(msg);
    return h("button", { class: cls + (mine ? " busy" : ""), disabled: !!busy, "aria-busy": mine ? "true" : null,
      onclick: (e) => { e.stopPropagation(); act(msg); } }, mine ? (BUSY_TEXT[msg.action] || "Working…") : text);
  }

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "style") el.style.cssText = v; // the CSP blocks style attributes, not the CSSOM
      else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null) el.append(kid);
    return el;
  }
  const svgNS = "http://www.w3.org/2000/svg";
  function svg(tag, attrs, ...kids) {
    const el = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    for (const kid of kids) if (kid != null) el.append(kid);
    return el;
  }

  const ICONS = {
    refresh: [["path", { d: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" }]],
    settings: [["path", { d: "M4 7h9M17 7h3M4 17h3M11 17h9" }], ["circle", { cx: 15, cy: 7, r: 2 }], ["circle", { cx: 9, cy: 17, r: 2 }]],
    power: [["path", { d: "M12 3v8M7 6.3a8 8 0 1 0 10 0" }]],
    chevron: [["path", { d: "M9 6l6 6-6 6" }]],
  };
  const icon = (name) => svg("svg", { viewBox: "0 0 24 24" }, ...ICONS[name].map(([t, a]) => svg(t, a)));

  const level = (pct) => (pct >= 90 ? "bad" : pct >= 70 ? "warn" : "ok");
  const round = (n) => Math.round(n);
  const remaining = () => data.settings.quotaDisplay === "remaining";
  const displayPct = (used) => remaining() ? Math.max(0, Math.min(100, 100 - used)) : used;
  // The slider can reach 99.9% used (0.1% left). Keep decimal subtraction out of the label and bridge.
  const thresholdPct = (pct, left) => left ? Number((100 - pct).toFixed(10)) : pct;
  const showLabel = (word) => {
    const labels = data.settings.quotaLabels || "left";
    return labels === "both" || labels === word;
  };
  const quotaSuffix = () => {
    const word = remaining() ? "left" : "used";
    return showLabel(word) ? " " + word : "";
  };
  const thresholdLabel = (value) => value + "%" + quotaSuffix();
  const quotaLabel = (used) => `${round(displayPct(used))}%${quotaSuffix()}`;
  const fillPct = (used) => typeof used === "number" ? Math.min(100, Math.max(0, displayPct(used))) : 0;
  const label = (acct) => acct.alias || acct.email || `#${acct.number}`;
  const hhmm = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });

  // "Updated just now", "Updated 4 min ago": the 30 s redraw keeps it current.
  function updatedAgo(t) {
    const m = Math.floor(Math.max(0, Date.now() - t) / 60000);
    return m < 1 ? "Updated just now" : m < 60 ? `Updated ${m} min ago` : `Updated ${dur(m * 60000)} ago`;
  }
  // OpenCode prices each slot's messages: "$76.50 of $180.00 in 30 days" (no limit until a 402 teaches one).
  function spendLine(acct) {
    const sp = acct.usage && acct.usage.spend;
    if (!sp || typeof sp.used !== "number") return null;
    let fmt;
    try { fmt = new Intl.NumberFormat([], { style: "currency", currency: sp.currency || "USD" }); }
    catch (e) { fmt = { format: (n) => n.toFixed(2) }; }
    const text = typeof sp.limit === "number" && sp.limit > 0
      ? `${fmt.format(sp.used)} of ${fmt.format(sp.limit)} in 30 days` : `${fmt.format(sp.used)} in 30 days`;
    return h("div", { class: "muted", text });
  }
  function dur(ms) {
    const m = Math.floor(ms / 60000);
    const d = Math.floor(m / 1440), hr = Math.floor((m % 1440) / 60);
    if (d) return `${d}d ${hr}h`;
    return hr ? `${hr}h ${m % 60}m` : `${m}m`;
  }
  function countdown(iso) {
    const ms = iso ? Date.parse(iso) - Date.now() : NaN;
    if (!isFinite(ms)) return "";
    return ms <= 0 ? "resetting" : dur(ms);
  }
  // "Resets in 2h (20:39)", or "Reset Tue 03:20" once it has passed: the figure above it is blank then.
  const resetLine = (iso) => (Date.parse(iso) <= Date.now() ? `Reset ${clock(iso)}` : `Resets in ${countdown(iso)} (${clock(iso)})`);
  function clock(iso) {
    const t = Date.parse(iso);
    if (!isFinite(t)) return "";
    const d = new Date(t);
    return Math.abs(t - Date.now()) > 20 * 3600000 ? `${d.toLocaleDateString([], { weekday: "short" })} ${hhmm(d)}` : hhmm(d);
  }

  // --- window model: every window tagged 5h/wk and account-wide vs per-model ---
  function norm(w, model, kind) {
    const short = w.durationS ? w.durationS <= 21600 : /5h/i.test(`${w.id} ${w.label}`);
    return { w, model, kind: kind || (short ? "5h" : "wk"), label: w.label || w.id || "" };
  }
  function wins(acct) {
    const out = (Array.isArray(acct.windows) ? acct.windows : []).map((w) => norm(w, !!w.scope));
    if (!out.some((x) => x.model)) { // Claude lists per-model limits under usage.scoped
      for (const s of (acct.usage && acct.usage.scoped) || []) {
        out.push(norm(Object.assign({}, s, { label: s.window ? s.name : `${s.name} weekly` }), true, s.window === "5h" ? "5h" : "wk"));
      }
    }
    // The row carries binding inside its usage object (lastGoodUsage when the reading is stale).
    const binding = (acct.usage || acct.lastGoodUsage || {}).binding;
    for (const x of out) x.binding = !!binding && binding === (x.model ? x.label : x.kind === "5h" ? "5h" : "7d");
    return out;
  }
  // Highest pct of a kind; account-wide windows win unless there are none (Antigravity is all scoped).
  function pick(ws, kind) {
    const k = ws.filter((x) => x.kind === kind && typeof x.w.pct === "number");
    const wide = k.filter((x) => !x.model);
    const pool = wide.length ? wide : k;
    return pool.length ? pool.reduce((a, b) => (b.w.pct > a.w.pct ? b : a)) : null;
  }
  function tight(acct) {
    const ws = wins(acct);
    const a = pick(ws, "5h"), b = pick(ws, "wk");
    return [a, b].filter(Boolean).reduce((x, y) => (!x || y.w.pct > x.w.pct ? y : x), null);
  }
  function runsOut(w) {
    const pe = Date.parse(w.projectedExhaustionAt), rs = Date.parse(w.resetsAt);
    return isFinite(pe) && isFinite(rs) && pe < rs && w.willLastToReset !== true ? { at: w.projectedExhaustionAt, before: rs - pe } : null;
  }
  // OpenCode's allowance is a 30-day window; anything longer than a week is named by its length.
  const days = (x) => (x.w.durationS > 8 * 86400 ? Math.round(x.w.durationS / 86400) : 0);
  const kindName = (x) => (x.kind === "5h" ? "5h" : days(x) ? `${days(x)}-day` : "Weekly");
  const kindShort = (x) => (x.kind === "5h" ? "5h" : days(x) ? `${days(x)}d` : "wk");
  function lasts(w) {
    return w.willLastToReset === true ? ". Lasts until reset" : "";
  }

  // --- logos ---
  const logoSrc = (id) => (dark.matches && DARK_LOGOS[id]) || LOGOS[id];
  const colorOf = (id) => COLORS[id] || "var(--neutral)";
  function logo(id) {
    const src = logoSrc(id);
    return src ? h("img", { src, alt: "", "data-p": id }) : h("span", { class: "dot", style: `background:${colorOf(id)}` });
  }
  const ltile = (id, sm) => h("span", { class: "ltile" + (sm ? " sm" : "") }, logo(id));
  const accent = (el, id) => { el.style.setProperty("--accent", colorOf(id)); return el; };
  const planOf = (prov) => {
    const a = (prov.accounts || []).find((x) => x.active) || (prov.accounts || [])[0];
    const p = (a && (a.plan || a.planType)) || prov.plan;
    return typeof p === "string" && p ? p : null;
  };

  // --- tooltip + rings ---
  const tip = () => document.getElementById("tip");
  function showTip(x, anchor) {
    const w = x.w, t = tip();
    const name = x.kind === "5h" ? (x.model ? x.label : "5-hour session") : (x.model ? x.label : "Weekly, all models");
    const ro = runsOut(w);
    const line = w.resetsAt
      ? `Resets in ${countdown(w.resetsAt)} (${clock(w.resetsAt)})${ro ? `. Runs out around ${clock(ro.at)}` : lasts(w)}`
      : "No active window";
    t.replaceChildren(h("b", { class: level(w.pct), text: `${name}` }), h("b", { class: level(w.pct), text: quotaLabel(w.pct) }), h("div", { text: line }));
    t.style.display = "block";
    placeTip(anchor);
  }
  // left of the ring, vertically centred on it; flips below when there is no room on the left
  function placeTip(anchor) {
    const t = tip(), r = anchor.getBoundingClientRect();
    let x = r.left - t.offsetWidth - 8, y = r.top + r.height / 2 - t.offsetHeight / 2;
    if (x < 6) { x = Math.min(window.innerWidth - t.offsetWidth - 6, r.left); y = r.bottom + 6; }
    t.style.left = Math.max(6, x) + "px";
    t.style.top = Math.max(6, Math.min(y, window.innerHeight - t.offsetHeight - 6)) + "px";
  }

  // outer = weekly, inner = 5h; each arc is its own element with a wider invisible hit area
  // The centre must stay inside the inner ring's hole (inner radius minus half its stroke);
  // shrink the text until it fits, since the real width depends on the system font.
  const HOLE = 2 * (17.5 - 2) - 6; // px of usable width/height, with a little air
  function fitCentre(c) {
    if (!c.isConnected) return requestAnimationFrame(() => c.isConnected && fitCentre(c));
    c.style.transform = "";
    const r = document.createRange(); r.selectNodeContents(c);
    const b = r.getBoundingClientRect();
    const k = Math.min(1, HOLE / Math.max(b.width, 1), HOLE / Math.max(b.height, 1));
    if (k < 1) c.style.transform = `scale(${k.toFixed(3)})`;
  }
  function ring(outer, inner) {
    const S = 54, C = S / 2;
    const box = h("div", { class: "ring" });
    const s = svg("svg", { viewBox: `0 0 ${S} ${S}` });
    const centre = h("div", { class: "c" });
    const best = [outer, inner].filter(Boolean).reduce((a, b) => (!a || b.w.pct > a.w.pct ? b : a), null);
    const setCentre = (x, text) => {
      centre.className = "c " + (x ? level(x.w.pct) : "");
      centre.style.color = x ? "var(--level)" : "";
      centre.replaceChildren(
        h("span", { class: "n" }, x ? String(round(displayPct(x.w.pct))) : "–", x ? h("span", { class: "u", text: "%" }) : null),
        h("small", { text: x ? text + quotaSuffix() : "" }));
      fitCentre(centre);
    };
    const rest = () => { box.className = "ring"; setCentre(best, best ? kindShort(best) : ""); tip().style.display = "none"; };
    const arcs = [];
    for (const [x, r, cls, sw, cls2, word] of [[outer, 24.5, "out", 4, "ho", "weekly"], [inner, 17.5, "in", 4, "hi", "5h"]]) {
      s.append(svg("circle", { class: "t", cx: C, cy: C, r, "stroke-width": sw }));
      if (!x) continue;
      const fill = fillPct(x.w.pct);
      const visible = fill > 0; // a round cap would paint a dot at 0%
      const arc = svg("circle", { class: `a ${cls} ${level(x.w.pct)}`, cx: C, cy: C, r, "stroke-width": sw, pathLength: 100,
        "stroke-dasharray": `${Math.max(fill, 2)} 100`, visibility: visible ? "visible" : "hidden" });
      const hit = svg("circle", { class: "hit", cx: C, cy: C, r });
      hit.addEventListener("mouseenter", () => { box.className = "ring " + cls2; setCentre(x, word === "5h" ? word : kindShort(x)); showTip(x, box); });
      hit.addEventListener("mouseleave", rest);
      arcs.push(arc, hit);
    }
    s.append(...arcs);
    box.append(s, centre);
    setCentre(best, best ? kindShort(best) : "");
    return box;
  }

  function bar(pct, notch) {
    const kids = [h("i", { style: `width:${fillPct(pct)}%` })];
    if (typeof notch === "number") kids.push(h("b", { style: `left:${fillPct(notch)}%` }));
    return h("div", { class: "bar " + (typeof pct === "number" ? level(pct) : "unknown") }, ...kids);
  }
  const chipWarn = (text) => h("span", { class: "chip warn" }, h("i"), text);
  function runsOutChip(w) {
    const ro = runsOut(w);
    return ro ? chipWarn(`Runs out around ${clock(ro.at)}, ${dur(ro.before)} before the reset`) : null;
  }

  function doSwitch(prov, acct) {
    const key = prov.id + ":" + acct.number;
    if (prov.capabilities.restartAfterSwitch && !(pending && pending.key === key)) {
      pending = { key };
      draw();
      return;
    }
    pending = null;
    act({ action: "switch", provider: prov.id, number: acct.number });
  }
  function switchButton(prov, acct) {
    if (!prov.capabilities.switch || acct.active) return null;
    const armed = pending && pending.key === prov.id + ":" + acct.number;
    const mine = busy === keyOf({ action: "switch", provider: prov.id, number: acct.number });
    return h("button", { class: "btn" + (armed ? " on" : "") + (mine ? " busy" : ""), disabled: !!busy, "aria-busy": mine ? "true" : null,
      text: mine ? BUSY_TEXT.switch : armed ? "Restart sessions? Confirm" : "Switch",
      onclick: (e) => { e.stopPropagation(); doSwitch(prov, acct); } });
  }

  function miniBars(acct) {
    const ws = wins(acct);
    const a = pick(ws, "5h"), b = pick(ws, "wk");
    const line = (x) => [h("span", { text: kindShort(x) }), bar(x.w.pct)];
    if (!a && !b) return h("div", { class: "mini2" }, h("span", { text: "5h" }), h("div", { class: "bar" }), h("span", { text: "wk" }), h("div", { class: "bar" }));
    return h("div", { class: "mini2" }, ...(a ? line(a) : []), ...(b ? line(b) : []));
  }
  // The account's use-plan line, worded as `ccswap list`'s "use" row; null when it has none.
  function useLine(acct) {
    const u = acct.usePlan;
    if (!u) return null;
    const at = u.until ? clock(u.until) : "?";
    const text = u.state === "use-now" ? `Use now · ${u.why || "7d resets soonest"}`
      : u.state === "waiting" ? `After ${at} · ${u.why || "5h full"}`
      : u.state === "blocked" ? `Blocked until ${at} · ${u.why || "7d"} full`
      : u.state === "unused" && typeof u.unusedPct === "number" ? `~${round(u.unusedPct)}% of 7d unused at reset ${at}`
      : u.state === "later" ? "Later" : null;
    return text && h("div", { class: "muted", text });
  }

  // An account row in a provider's tab: email and its bars, then its actions.
  function otherRow(prov, acct) {
    const caps = prov.capabilities;
    const email = h("span", { class: "em", title: label(acct), text: label(acct) + (acct.disabled ? " (disabled)" : "") });
    return h("div", { class: "acctwrap" }, h("div", { class: "acct" }, email, miniBars(acct)), spendLine(acct), useLine(acct),
      h("div", { class: "actions" }, h("span", { class: "spacer" }), switchButton(prov, acct),
        caps.disable ? actBtn(acct.disabled ? "Enable" : "Disable", { action: "toggleDisabled", provider: prov.id, number: acct.number, disabled: !acct.disabled }) : null,
        actBtn("Remove", { action: "remove", provider: prov.id, number: acct.number })));
  }

  function autoOn(prov) { return !!(prov.autoSwitch && prov.autoSwitch.enabled); }
  function autoChip(text, onclick, title) {
    return h(onclick ? "button" : "span", { class: "chip", onclick, title }, h("i"), text);
  }
  function failureRow(prov) {
    const f = prov.autoSwitch && prov.autoSwitch.failure;
    if (!f) return null;
    return h("div", { class: "actions" }, h("span", { class: "err", text: f }),
      actBtn("Restart", { action: "restartEngine", provider: prov.id }));
  }

  // The account an overview row reports on: the active one, or for a provider that picks per run
  // (OpenCode) the enabled account with the most room.
  function rowAccount(prov) {
    const accts = prov.accounts || [];
    const active = accts.find((a) => a.active);
    if (active || prov.capabilities.switch) return active || null;
    const used = (a) => { const t = tight(a); return t ? t.w.pct : Infinity; };
    return accts.filter((a) => !a.disabled).reduce((x, y) => (!x || used(y) < used(x) ? y : x), null);
  }

  // One row per provider: logo, name and plan, whose numbers these are, when the binding window
  // resets, and the 5h/weekly ring. The row opens the provider's tab, where the accounts are.
  function overviewCard(prov) {
    const open = () => { tab = prov.id; pending = null; draw(); };
    const row = h("div", { class: "pcard", role: "button", tabindex: "0", "aria-label": `Open ${prov.label}`, onclick: open,
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } } });
    const accts = prov.accounts || [];
    const acct = rowAccount(prov);
    const active = acct && acct.active ? acct : null;
    const ws = acct ? wins(acct) : [];
    const outer = pick(ws, "wk"), inner = pick(ws, "5h");
    const bind = acct ? tight(acct) : null;
    const plan = planOf(prov);
    const who = active ? label(active) + (accts.length > 1 ? ` · ${accts.length} accounts` : "")
      : !prov.capabilities.switch && accts.length ? `${accts.length} account${accts.length > 1 ? "s" : ""} · picks one per run`
      : accts.length ? "No active account" : "No accounts yet";
    const ro = bind && runsOut(bind.w);
    let when = prov.refreshing ? "Refreshing…" : acct ? "No usage reading yet" : "";
    if (bind) when = (bind.model && bind.kind === "wk" ? bind.label : kindName(bind)) + (ro ? ` runs out around ${clock(ro.at)}`
      : bind.w.resetsAt ? ` resets in ${countdown(bind.w.resetsAt)}${lasts(bind.w)}` : ", no active window");
    row.append(h("div", { class: "head" }, ltile(prov.id),
      h("div", { class: "meta" },
        h("div", { class: "name" }, h("span", { text: prov.label }), plan ? h("span", { class: "chip plan", text: plan }) : null),
        h("div", { class: "sub", title: who, text: who }),
        prov.error ? h("div", { class: "sub err", title: prov.error, text: prov.error })
          : when ? h("div", { class: "sub" + (ro ? " warnt" : ""), text: when }) : null),
      outer || inner ? ring(outer, inner) : null,
      h("span", { class: "chev", "aria-hidden": "true" }, icon("chevron"))));
    const fail = failureRow(prov);
    if (fail) row.append(fail);
    if (active && active.note) row.append(h("div", { class: "note", text: active.note }));
    return row;
  }

  // --- provider detail ---
  function winBlock(x) {
    const w = x.w;
    const name = x.model ? x.label : kindName(x);
    const known = typeof w.pct === "number";  // null: no reading, not 0% used
    const wrap = h("div", { class: "win " + (known ? level(w.pct) : "unknown") + (x.model ? " model" : "") },
      h("div", { class: "l" },
        h("span", { class: "n" }, name, x.model ? h("small", { text: "per-model" }) : (x.kind === "wk" ? h("small", { text: "all models" }) : null),
          x.binding ? h("small", { text: "binding" }) : null),
        h("span", { style: "color:var(--level);font-weight:600", text: known ? quotaLabel(w.pct) : "?" })),
      bar(w.pct, w.expectedPct),
      w.resetsAt ? h("div", { class: "muted", text: resetLine(w.resetsAt) }) : null);
    if (known && typeof w.expectedPct === "number" && !x.model) {
      const d = round(w.pct - w.expectedPct);
      const ro = runsOut(w);
      wrap.append(h("div", { class: "pace" + (w.aheadOfPace ? " ahead" : ""),
        text: (w.aheadOfPace ? `Pace: ahead +${d} pts` : `Pace: ${Math.abs(d)} pts under budget`)
          + (ro ? `. Runs out around ${clock(ro.at)}` : lasts(w)) }));
    }
    return wrap;
  }

  // Words from `ccswap switch --strategy` help.
  const STRATEGY = {
    "best": ["Best", "Moves to the account with the most room left."],
    "next-available": ["Next available", "Moves to the next account, skipping any at their limit."],
    "consume-first": ["Consume first", "Moves to the account whose weekly limit resets soonest, so no quota is lost at a reset."],
  };
  function switchCard(prov, strategies) {
    const saved = data.settings && data.settings.strategy;
    const pick = chosen[prov.id] || (strategies.includes(saved) ? saved : strategies[0]);
    const seg = h("div", { class: "seg full", role: "radiogroup", "aria-label": "Strategy" }, ...strategies.map((s) =>
      h("button", { class: s === pick ? "sel" : "", role: "radio", "aria-checked": String(s === pick), text: (STRATEGY[s] || [s])[0],
        onclick: () => { chosen[prov.id] = s; draw(); } })));
    return h("section", { class: "card" },
      h("div", { class: "actions" }, h("span", { class: "title", text: "Switch account" }), h("span", { class: "spacer" }),
        actBtn("Switch", { action: "rotate", provider: prov.id, strategy: pick }, "btn on")),
      seg, STRATEGY[pick] ? h("div", { class: "muted", text: STRATEGY[pick][1] }) : null);
  }

  function providerTab(prov) {
    const caps = prov.capabilities;
    const wrap = accent(h("div", {}), prov.id);
    const active = (prov.accounts || []).find((a) => a.active);
    const ws = active ? wins(active) : [];
    if (prov.error) wrap.append(h("div", { class: "card err", text: prov.error }));
    const fail = failureRow(prov);
    if (fail) wrap.append(h("div", { class: "card" }, fail));
    const plan = planOf(prov);
    wrap.append(h("div", { class: "row phead" }, h("span", { class: "title", text: prov.label }),
      plan ? h("span", { class: "chip plan", text: plan }) : null, h("span", { class: "spacer" }),
      caps.autoSwitch && prov.autoSwitch
        ? (autoOn(prov) ? autoChip("Auto on", () => post({ action: "toggleAuto", provider: prov.id, enabled: false }))
          : h("button", { class: "chip", text: "Auto off", onclick: () => post({ action: "toggleAuto", provider: prov.id, enabled: true }) }))
        : null));
    if (active) {
      const age = typeof active.usageAgeSeconds === "number" ? `checked ${dur(active.usageAgeSeconds * 1000) || "0m"} ago` : "";
      wrap.append(h("div", { class: "row" }, h("span", { class: "em", text: label(active) + (active.disabled ? " (disabled)" : "") }),
        h("span", { class: "chip active", text: "Active" }), h("span", { class: "muted", text: age })));
      if (active.note) wrap.append(h("div", { class: "note", text: active.note }));
      if (active.loginNote) wrap.append(h("div", { class: "muted", text: active.loginNote }));
      const use = useLine(active);
      if (use) wrap.append(use);
      const hero = pick(ws, "5h") || pick(ws, "wk");
      if (hero) {
        const w = hero.w;
        const card = h("section", { class: "card hero big " + level(w.pct) });
        card.append(h("div", { class: "head" },
          h("div", { class: "meta" }, h("div", { class: "name" }, hero.model ? hero.label : hero.kind === "5h" ? "Session" : "Weekly",
            hero.binding ? h("small", { text: " binding" }) : null),
            h("div", { class: "sub", text: hero.kind === "5h" ? "5-hour window" : "weekly window" })),
          h("div", { class: "pct" }, `${round(displayPct(w.pct))}`, h("small", { text: "%" + quotaSuffix() }))));
        card.append(h("div", { style: "margin:10px 0 6px" }, bar(w.pct, w.expectedPct)));
        if (w.resetsAt) card.append(h("div", { class: "muted", text: `Resets in ${countdown(w.resetsAt)} (${clock(w.resetsAt)})` }));
        const chip = runsOutChip(w);
        if (chip) card.append(h("div", { class: "actions" }, chip));
        wrap.append(card);
      }
      const rest = ws.filter((x) => x !== hero).sort((a, b) => (a.model - b.model) || (a.kind === b.kind ? 0 : a.kind === "wk" ? -1 : 1));
      if (rest.length) wrap.append(h("section", { class: "card" }, ...rest.map(winBlock)));
    }
    const strategies = caps.strategies || [];
    if (strategies.length && (prov.accounts || []).length > 1) wrap.append(switchCard(prov, strategies));

    const others = (prov.accounts || []).filter((a) => !a.active);
    const adding = busy === keyOf({ action: "addLogin", provider: prov.id }) || busy === keyOf({ action: "addToken", provider: prov.id });
    const add = h("button", { class: "btn" + (adding ? " busy" : ""), text: adding ? BUSY_TEXT.addLogin : "+ Add", disabled: !!busy,
      "aria-busy": adding ? "true" : null, "aria-expanded": String(addOpen), onclick: () => { addOpen = !addOpen; tokenOpen = false; draw(); } });
    const oc = h("section", { class: "card" }, h("div", { class: "actions" }, h("span", { class: "sect", text: !others.length ? "Add an account" : active ? "Other accounts" : "Accounts" }), h("span", { class: "spacer" }), add));
    if (addOpen && prov.addCommand) {
      oc.append(h("div", { class: "menu hint" }, h("span", { text: "Sign in from Terminal" }),
        h("code", { text: prov.addCommand }), h("span", { class: "muted", text: "Run it once per account." })));
    } else if (addOpen) {
      const choice = (title, sub, onclick) => h("button", { class: "choice", onclick }, h("span", { text: title }), h("span", { class: "muted", text: sub }));
      oc.append(h("div", { class: "menu" },
        choice("Current login", `Saves the account ${prov.label} is signed in to`, () => { addOpen = false; act({ action: "addLogin", provider: prov.id }); }),
        prov.addToken ? choice("Setup token or API key", "Same as ccswap add-token", () => { addOpen = false; tokenOpen = true; draw(); }) : null));
    }
    if (prov.addToken && tokenOpen) oc.append(tokenForm(prov));
    oc.append(...others.map((a) => otherRow(prov, a)));
    wrap.append(oc);

    // Tools for the active account, under its email so it's clear which account they act on.
    const tools = [];
    if (prov.id === "claude") tools.push(actBtn("Refresh credentials", { action: "refreshCreds" }));
    if (active && caps.disable) tools.push(actBtn(active.disabled ? "Enable" : "Disable", { action: "toggleDisabled", provider: prov.id, number: active.number, disabled: !active.disabled }));
    if (active) tools.push(actBtn("Remove", { action: "remove", provider: prov.id, number: active.number }, "btn bad"));
    if (active && tools.length) {
      // Laid out like an Other accounts row, so the two cards read the same way.
      wrap.append(h("section", { class: "card" }, h("div", { class: "sect", text: "Active account" }),
        h("div", { class: "acctwrap" }, h("div", { class: "acct" }, h("span", { class: "em", title: label(active), text: label(active) + (active.disabled ? " (disabled)" : "") })),
          h("div", { class: "actions" }, h("span", { class: "spacer" }), ...tools))));
    }
    return wrap;
  }

  // Same as `ccswap add-token [TOKEN] [--email]`: the token is required, the email only labels it.
  function tokenForm(prov) {
    const token = h("input", { type: "password", autocomplete: "off", id: "tok", spellcheck: "false" });
    const email = h("input", { type: "email", autocomplete: "off", id: "tokmail", placeholder: "Detected from the token" });
    const add = h("button", { class: "btn on", text: "Add", disabled: true, onclick: () => {
      const msg = { action: "addToken", provider: prov.id, email: email.value.trim(), token: token.value.trim() };
      token.value = ""; tokenOpen = false;
      act(msg);
    } });
    token.addEventListener("input", () => { add.disabled = !token.value.trim(); });
    return h("div", { class: "tokform" },
      h("div", { class: "sect", text: "Add a setup token or API key" }),
      h("label", { for: "tok", text: "Setup token or API key" }), token,
      h("div", { class: "muted", text: "Get a setup token with claude setup-token in Terminal." }),
      h("label", { for: "tokmail", text: "Email (optional)" }), email,
      h("div", { class: "actions" }, h("span", { class: "spacer" }),
        h("button", { class: "btn", text: "Cancel", onclick: () => { tokenOpen = false; draw(); } }), add));
  }

  // --- settings ---
  function setRow(text, sub, control, stacked) {
    return h("div", { class: "set" + (stacked ? " col" : "") },
      h("div", { class: "tx" }, h("span", { text }), sub ? h("small", { text: sub }) : null), control);
  }
  function sw(on, onclick, label) {
    return h("button", { class: "sw", role: "switch", "aria-label": label, "aria-checked": on ? "true" : "false", onclick });
  }
  function seg(options, current, onpick, full) {
    return h("div", { class: "seg" + (full ? " full" : "") }, options.map(([v, text, id, name]) =>
      h("button", { class: v === current ? "sel" : "", "aria-pressed": String(v === current), "aria-label": name, title: name,
        onclick: () => onpick(v) }, id ? logo(id) : null, text)));
  }
  function selectRow(text, options, current, action) {
    const sel = h("select", {}, options.map(([v, l]) => h("option", { value: v, text: l, selected: v === current })));
    sel.addEventListener("change", () => post({ action, value: Number(sel.value) }));
    return setRow(text, null, sel);
  }
  function group(title, ...rows) {
    return h("div", {}, h("div", { class: "sect", text: title }), h("section", { class: "card" }, ...rows));
  }

  function settingsTab() {
    const s = data.settings;
    const wrap = h("div", {}, h("div", { class: "row phead" }, h("span", { class: "title", text: "Settings" })));
    const ci = s.claudeIntegrations || {};
    const launchAtLogin = s.launchAtLogin === "on" || s.launchAtLogin === "requiresApproval";
    const names = { statusline: "Claude Code statusline", mod: "Claude Code mod" };
    const iv = REFRESH.includes(s.refreshInterval) ? REFRESH : REFRESH.concat(s.refreshInterval).sort((a, b) => a - b);
    wrap.append(group("General",
      setRow("Quota display", null, seg([["used", "Count up"], ["remaining", "Count down"]], s.quotaDisplay || "used",
        (v) => post({ action: "setQuotaDisplay", value: v }))),
      setRow("Quota labels", "Add the word after the percentage", h("div", { class: "seg quota-labels", role: "group", "aria-label": "Quota labels" },
        ["used", "left"].map((word) => {
          const on = showLabel(word);
          return h("button", { class: on ? "sel" : "", text: word === "left" ? "Left" : "Used", "aria-pressed": String(on),
            onclick: () => post({ action: "toggleQuotaLabel", value: word }) });
        }))),
      selectRow("Refresh every", iv.map((v) => [v, `${v} s`]), s.refreshInterval, "setInterval"),
      setRow("Launch at login", s.launchAtLogin === "requiresApproval" ? "Allow ccswap in System Settings › General › Login Items." : null,
        sw(launchAtLogin, () => post({ action: "setLaunchAtLogin", value: !launchAtLogin }), "Launch at login")),
      setRow("Style", null, seg([["popover", "Popover"], ["classic", "Classic"]], s.style, (v) => post({ action: "setStyle", value: v }))),
      setRow("Background", null, seg([["translucent", "Translucent"], ["solid", "Solid"]], s.background === "solid" ? "solid" : "translucent",
        (v) => post({ action: "setBackground", value: v }))),
      ...Object.keys(ci).map((key) => setRow(names[key] || `Claude ${key}`, null, sw(ci[key], () => post({ action: "toggleIntegration", key }))))));
    wrap.append(group("Menu bar title",
      setRow("Show", "Auto follows the account closest to its limit",
        seg([["auto", "Auto"]].concat(data.providers.map((p) => [p.id, null, p.id, p.label])), data.title.setting,
          (v) => post({ action: "setTitleProvider", value: v }), true), true),
      setRow("Percentages", null, seg(TITLE_PCT.map((v) => [v, v === "both" ? "Both" : v === "off" ? "Off" : v]), s.titlePct,
        (v) => post({ action: "setTitlePct", value: v }))),
      setRow("Account name", null, sw(s.showAccountName, () => post({ action: "toggleName", value: !s.showAccountName }))),
      setRow("Per-model limits", "e.g. Fable", sw(s.titleScoped, () => post({ action: "toggleScoped", value: !s.titleScoped })))));
    const capable = data.providers.filter((x) => x.capabilities.autoSwitch && x.autoSwitch);
    wrap.append(group("Auto-switch",
      ...capable.map((p) => setRow(p.label, null, sw(p.autoSwitch.enabled,
        () => post({ action: "toggleAuto", provider: p.id, enabled: !p.autoSwitch.enabled })))),
      (() => {
        const left = remaining();
        const value = thresholdPct(s.threshold, left);
        const label = thresholdLabel(value);
        const out = h("span", { class: "muted", text: label });
        const rng = h("input", { type: "range", min: left ? 0.1 : 40, max: left ? 60 : 99.9, step: 0.1,
          value, "aria-label": "Switch at", "aria-valuetext": label });
        rng.addEventListener("input", () => {
          out.textContent = thresholdLabel(rng.value);
          rng.setAttribute("aria-valuetext", out.textContent);
        });
        rng.addEventListener("change", () => post({ action: "setThreshold", value: thresholdPct(Number(rng.value), left) }));
        return setRow("Switch at", null, h("div", { class: "row" }, rng, out));
      })()));
    const lines = Array.isArray(data.history) ? data.history : [];
    wrap.append(group("Switch history", ...lines.map((l) => h("div", { class: "logline", text: l })),
      lines.length ? null : h("div", { class: "muted", text: "No switches logged yet" }),
      h("div", { class: "actions" }, h("button", { class: "btn", text: "Open log", onclick: () => post({ action: "openLog" }) }))));
    return wrap;
  }

  // --- chrome ---
  // The header and the provider strip stay put in every view, so switching is one click in the strip.
  // The ccswap mark, filled along its loop like the menu bar glyph (menubar_popover.tightest_used_pct).
  const MARK_LOOP = "M 58.446 76.364 C 54.762 79.240 50.343 81.024 45.695 81.512 C 41.046 82.000 36.353 81.171 32.152 79.122 C 27.951 77.072 24.411 73.883 21.934 69.919 C 19.457 65.955 18.144 61.374 18.144 56.700 C 18.144 52.026 19.457 47.445 21.934 43.481 C 24.411 39.517 27.951 36.328 32.152 34.278 C 36.353 32.229 41.046 31.401 45.695 31.888 C 50.343 32.376 54.762 34.160 58.446 37.036 C 62.130 34.160 66.549 32.376 71.197 31.888 C 75.846 31.401 80.539 32.229 84.740 34.278 C 88.941 36.328 92.481 39.517 94.958 43.481 C 97.435 47.445 98.748 52.026 98.748 56.700 C 98.748 61.374 97.435 65.955 94.958 69.919 C 92.481 73.883 88.941 77.072 84.740 79.122 C 80.539 81.171 75.846 82.000 71.197 81.512 C 66.549 81.024 62.130 79.240 58.446 76.364 Z";
  function headMark() {
    const p = data.providers.find((x) => x.id === (data.title && data.title.resolved));
    const a = p && (p.accounts || []).find((x) => x.active);
    const ws = (a && a.windows) || [];
    const pcts = (ws.filter((w) => !w.scope).length ? ws.filter((w) => !w.scope) : ws).map((w) => w.pct).filter((x) => typeof x === "number");
    const fill = pcts.length ? fillPct(Math.max(...pcts)) : 0;
    const s = svg("svg", { viewBox: "12.19 25.45 92.51 62.5", "aria-hidden": "true" },
      svg("path", { d: MARK_LOOP, class: "mt" }));
    if (fill > 0) s.append(svg("path", { d: MARK_LOOP, class: "mf", pathLength: 100, "stroke-dasharray": `${fill} 101` }));
    return s;
  }
  function drawHead() {
    const head = document.getElementById("head");
    const any = data.providers.some(autoOn);
    const left = remaining();
    const threshold = thresholdLabel(thresholdPct(data.settings.threshold, left));
    head.replaceChildren(h("span", { class: "tile" }, headMark()), h("span", { class: "title", text: "ccswap" }),
      h("span", { class: "spacer" }),
      h("button", { class: "chip", title: any ? `Auto-switch strategy: ${data.settings.strategy || "best"}` : "Auto-switch is off",
        onclick: () => {
          tab = "settings"; draw();
          document.querySelector("input[type=range]").focus();
        } }, any ? h("i") : null, `${any ? "Auto" : "Switch"} at ${threshold}`));
  }

  // Option B: the active account's tightest window wraps the provider logo as a ring.
  function tabRing(p) {
    const a = rowAccount(p);
    const t = a && tight(a);
    const fill = t ? fillPct(t.w.pct) : 0;
    const s = svg("svg", { viewBox: "0 0 26 26", "aria-hidden": "true" }, svg("circle", { class: "t", cx: 13, cy: 13, r: 11.85 }));
    if (fill > 0) s.append(svg("circle", { class: "a", cx: 13, cy: 13, r: 11.85, pathLength: 100, "stroke-dasharray": `${Math.max(fill, 2)} 100` }));
    const tipText = t ? `${p.label} ${t.kind === "5h" ? "5-hour" : kindName(t).toLowerCase()} limit: ${quotaLabel(t.w.pct)}` : p.label;
    return { ring: h("span", { class: "tring " + (t ? level(t.w.pct) : "") }, s, logo(p.id)), tipText };
  }
  function drawTabs() {
    const tabs = document.getElementById("tabs");
    const mk = (id, kid, name, tipText) => h("button", { role: "tab", class: tab === id ? "sel" : "", title: tipText || name, "aria-label": name,
      onclick: () => { tab = id; pending = null; draw(); } }, kid);
    tabs.replaceChildren(mk("overview", h("span", { class: "all", text: "All" }), "All"),
      ...data.providers.map((p) => {
        const { ring, tipText } = tabRing(p);
        // logo only; the provider name is the accessible label, the tooltip adds the usage
        return mk(p.id, ring, p.label, tipText);
      }));
  }

  function draw() {
    if (!data) return;
    tip().style.display = "none"; // the hovered ring is about to be replaced and won't get mouseleave
    const view = document.getElementById("view");
    const keep = view.scrollTop;
    const prov = data.providers.find((p) => p.id === tab);
    if (!prov && tab !== "overview" && tab !== "settings") tab = "overview";
    // Reduce transparency (macOS accessibility) wins over the setting: tints need the material behind them.
    document.documentElement.dataset.bg = data.settings.background === "solid" || data.reduceTransparency ? "solid" : "translucent";
    drawHead();
    drawTabs();
    view.replaceChildren();
    if (note && note.until > Date.now()) view.append(h("div", { class: "card " + (note.bad ? "err" : "note"), text: note.text }));
    if (data.update) view.append(h("div", { class: "card note" }, h("div", { class: "actions" },
      h("span", { text: `ccswap ${data.update.version} is available` }), actBtn("Update", { action: "upgrade" }))));
    if (tab === "overview" && data.health && data.health.attention && data.health.label) {
      view.append(h("div", { class: "card err", text: data.health.label }));
    }
    if (tab === "overview") view.append(h("section", { class: "list" }, data.providers.map(overviewCard)));
    else if (tab === "settings") view.append(settingsTab());
    else view.append(providerTab(prov));
    view.scrollTop = keep;
    const gear = document.getElementById("f-settings");
    gear.classList.toggle("sel", tab === "settings");
    gear.setAttribute("aria-pressed", String(tab === "settings"));
    const at = data.lastCheckedAt;
    const checked = document.getElementById("checked");
    checked.textContent = checking() ? "Checking…" : at ? updatedAgo(at * 1000) : "Not checked yet";
    checked.title = at ? "Last checked " + hhmm(new Date(at * 1000)) : "";
    document.getElementById("f-refresh").classList.toggle("spin", checking());
    dirty = false;
  }

  function editing() {
    const a = document.activeElement;
    return a && (a.tagName === "INPUT" || a.tagName === "SELECT");
  }

  window.ccswap = {
    render(payload) {
      const modeChanged = data && (data.settings.quotaDisplay !== payload.settings.quotaDisplay ||
        data.settings.quotaLabels !== payload.settings.quotaLabels);
      data = payload;
      if (editing() && !modeChanged) { dirty = true; drawHead(); return; } // keep the field while its saved threshold updates the header
      draw();
    },
    reply(r) {
      // refused because another action is still running: that one's reply clears busy
      if (r.busy) { note = { text: r.error || "Another action is still running", bad: true, until: Date.now() + 5000 }; if (!editing()) draw(); return; }
      busy = null;
      clearTimeout(busyTimer);
      if (r.note && r.ok) note = { text: r.note, until: Date.now() + 8000 };
      else if (r.restart && r.ok) note = { text: "Restart running sessions to use the new account.", until: Date.now() + 8000 };
      else if (!r.ok && !r.cancelled) note = { text: r.error || "Action failed", bad: true, until: Date.now() + 5000 };
      if (!editing()) draw();
    },
  };

  document.addEventListener("focusout", () => setTimeout(() => { if (dirty && !editing()) draw(); }, 0));
  for (const [id, name] of [["f-refresh", "refresh"], ["f-settings", "settings"], ["f-quit", "power"]]) document.getElementById(id).append(icon(name));
  document.getElementById("f-refresh").addEventListener("click", () => post({ action: "refresh" }));
  // The gear toggles: a second click goes back to All.
  document.getElementById("f-settings").addEventListener("click", () => { tab = tab === "settings" ? "overview" : "settings"; pending = null; draw(); });
  document.getElementById("f-quit").addEventListener("click", () => post({ action: "quit" }));
  dark.addEventListener("change", () => { if (!editing()) draw(); });
  setInterval(() => { if (!editing()) draw(); }, 30000); // countdowns
  post({ action: "ready" });
})();
