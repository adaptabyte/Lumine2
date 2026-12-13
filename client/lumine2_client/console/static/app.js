"use strict";

/* Lumine2 Console: one page, live over Server-Sent Events. */

const $ = (id) => document.getElementById(id);
const nf = new Intl.NumberFormat();
const BUDGET_MS = 200;
const MAX_STEPS = 600;

const S = {
  session: null,
  settings: null,
  health: null,
  steps: [],
  byIndex: new Map(),
  logs: [],
  run: 0,
  connected: false,
  everConnected: false,
  skew: 0,
  tab: localStorage.getItem("lumine.tab") || "thoughts",
  shown: null,
  dirty: new Set(),
  stepsLimit: 120,
};

/* ---------------------------------------------------------------- helpers */

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, ...children) {
  const node = document.createElementNS(SVGNS, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined) continue;
    if (key === "text") node.textContent = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child) node.append(child);
  return node;
}

function icon(name, cls) {
  const s = svg("svg", { class: cls || null, "aria-hidden": "true" });
  s.append(svg("use", { href: `#i-${name}` }));
  return s;
}

const now = () => Date.now() / 1000 + S.skew;

function fmtMs(ms) {
  if (ms === null || ms === undefined || !isFinite(ms)) return "—";
  return ms >= 10000 ? `${(ms / 1000).toFixed(1)} s` : `${nf.format(Math.round(ms))} ms`;
}

function fmtClock(seconds) {
  seconds = Math.max(0, Math.floor(seconds));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

function fmtTime(t) {
  return new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
}

function fmtTokens(n) {
  if (n === null || n === undefined) return "—";
  return n >= 10000 ? `${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}K` : nf.format(n);
}

function quantile(sorted, q) {
  if (!sorted.length) return null;
  const pos = (sorted.length - 1) * q, lo = Math.floor(pos), hi = Math.ceil(pos);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

const KEY_LABEL = {
  lmb: "LMB", rmb: "RMB", mmb: "MMB", space: "Space", shift: "Shift", shiftright: "R-Shift",
  ctrl: "Ctrl", ctrlright: "R-Ctrl", alt: "Alt", altright: "R-Alt", esc: "Esc", tab: "Tab",
  enter: "Return", capslock: "Caps", backspace: "⌫", up: "↑", down: "↓", left: "←", right: "→",
};
const keyLabel = (key) => KEY_LABEL[String(key).toLowerCase()] || String(key).toUpperCase();

const GAME_NAMES = { genshin_impact: "Genshin Impact", cyberpunk_2077: "Cyberpunk 2077", spider_man_2: "Spider-Man 2", hollow_knight: "Hollow Knight" };
function gameName(game) {
  if (!game) return { name: "No game", lang: "" };
  const info = ((S.settings || {}).game_info || {})[game];
  if (info && info.name) return { name: info.name, lang: info.custom ? "Custom" : info.lang || "" };
  const match = game.match(/^(.*?)[_-](en|cn|zh)$/);
  const base = match ? match[1] : game;
  const name = GAME_NAMES[base] || base.split(/[_-]/).map((w) => w.charAt(0).toUpperCase() + w.slice(1)).join(" ");
  const lang = match ? (match[2] === "en" ? "English" : "Chinese") : "";
  return { name, lang };
}

const frameUrl = (step) => `/api/frame/${step.run ?? S.run}/${step.i}.jpg`;

function state() {
  if (!S.connected) return S.everConnected ? "offline" : "connecting";
  return S.session ? S.session.state : "connecting";
}
const active = () => ["starting", "running", "paused"].includes(state());

/* ---------------------------------------------------------------- network */

async function post(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Lumine-Console": "1" },
    body: JSON.stringify(body || {}),
  });
  let data = {};
  try { data = await response.json(); } catch (_) { /* empty */ }
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  if (data.session) applySession(data.session);
  if (data.settings) { S.settings = data.settings; invalidate("settings", "task", "title"); }
  return data;
}

let source = null;
function connect() {
  if (source) source.close();
  source = new EventSource("/api/events");
  source.addEventListener("snapshot", (e) => applySnapshot(JSON.parse(e.data)));
  source.addEventListener("state", (e) => applySession(JSON.parse(e.data)));
  source.addEventListener("step", (e) => applyStep(JSON.parse(e.data)));
  source.addEventListener("log", (e) => applyLog(JSON.parse(e.data)));
  source.addEventListener("health", (e) => { S.health = JSON.parse(e.data); invalidate("health", "status"); });
  source.addEventListener("settings", (e) => { S.settings = JSON.parse(e.data); invalidate("settings", "task", "title"); });
  source.addEventListener("reset", (e) => {
    S.run = JSON.parse(e.data).run;
    S.steps = []; S.byIndex.clear(); S.shown = null; S.counts = { steps: 0, thoughts: 0 };
    $("liveFrame").hidden = true;
    invalidate("all");
  });
  source.onopen = () => { S.connected = true; S.everConnected = true; $("banner").hidden = true; invalidate("status", "controls"); };
  source.onerror = () => {
    S.connected = false;
    $("banner").hidden = !S.everConnected;
    invalidate("status", "controls");
  };
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (!source || source.readyState === EventSource.CLOSED) connect();
  else recheckServer();
});

function applySnapshot(data) {
  S.connected = true; S.everConnected = true;
  $("banner").hidden = true;
  S.settings = data.settings;
  S.health = data.health;
  S.run = data.run;
  S.steps = []; S.byIndex.clear(); S.shown = null;
  for (const step of data.steps || []) addStep(Object.assign({ run: data.run }, step));
  S.logs = data.logs || [];
  applySession(data.session);
  const last = S.steps[S.steps.length - 1];
  if (last) { showFrame(lastWithFrame()); }
  invalidate("all");
  // The console checked the server when it started, possibly hours ago.
  recheckServer();
}

function applySession(session) {
  // A command's reply and the live updates come over different connections,
  // so the reply to Stop can land after the update saying the run has ended.
  // Keep the newest state, or the page would wait on "Stopping" for good.
  if (S.session && S.session.now && session.now && session.now < S.session.now) return;
  const previous = S.session ? S.session.state : null;
  S.session = session;
  if (session.now) S.skew = session.now - Date.now() / 1000;
  if (previous && previous !== session.state) {
    if (session.state === "paused" && session.paused_by === "mouse") toast("Paused — you're using the mouse", "warn", "pause");
    if (session.state === "error" && session.error) toast("Lumine2 stopped with an error", "bad", "warn");
  }
  invalidate("status", "controls", "live", "task", "title", "clock");
}

function addStep(step) {
  const existing = S.byIndex.get(step.i);
  if (existing) { Object.assign(existing, step); return existing; }
  S.byIndex.set(step.i, step);
  S.steps.push(step);
  if (S.steps.length > 1 && S.steps[S.steps.length - 2].i > step.i) S.steps.sort((a, b) => a.i - b.i);
  while (S.steps.length > MAX_STEPS) S.byIndex.delete(S.steps.shift().i);
  return step;
}

function applyStep(data) {
  const isNew = !S.byIndex.has(data.i);
  const step = addStep(Object.assign({ run: S.run }, data));
  if (isNew && step.frame && (!S.shown || step.i > S.shown.i)) showFrame(step);
  if (data.exec_t && step.status === "executing") animateHud(step);
  if (isNew && step.think && step.thought) showCaption(step);
  invalidate(step.think ? "thoughts" : null, "steps", "stats", "chips", "clock");
}

function applyLog(line) {
  S.logs.push(line);
  if (S.logs.length > 500) S.logs.shift();
  invalidate("log");
}

/* ---------------------------------------------------------------- render loop */

let scheduled = false;
function invalidate(...parts) {
  for (const part of parts) if (part) S.dirty.add(part);
  if (!scheduled) { scheduled = true; requestAnimationFrame(flush); }
}

let lastListRender = 0;
function flush() {
  scheduled = false;
  const d = S.dirty;
  const all = d.has("all");
  if (all || d.has("status")) renderStatus();
  if (all || d.has("title")) renderTitle();
  if (all || d.has("controls")) renderControls();
  if (all || d.has("live")) renderLive();
  if (all || d.has("chips")) renderChips();
  if (all || d.has("task")) renderTask();
  if (all || d.has("clock")) renderClock();
  if (all || d.has("settings")) renderSettings();
  if (all || d.has("health")) renderHealth();
  const t = performance.now();
  const lists = ["thoughts", "steps", "stats", "log"].filter((p) => all || d.has(p));
  if (lists.length && t - lastListRender < 220 && !all) {
    // Batch list work to ~4 fps; the live view stays per-frame.
    S.dirty = new Set(lists);
    setTimeout(() => invalidate(), 230 - (t - lastListRender));
    return;
  }
  if (lists.length) lastListRender = t;
  if ((all || d.has("thoughts")) && S.tab === "thoughts") renderThoughts();
  if ((all || d.has("steps")) && S.tab === "steps") renderSteps();
  if ((all || d.has("stats")) && S.tab === "stats") {
    // Stats move slowly; redraw once a second, and never under a finger on the chart.
    if (all || d.has("stats-now") || (!S.chartHover && t - (S.statsAt || 0) > 1000)) { renderStats(); S.statsAt = t; }
    else setTimeout(() => invalidate("stats"), 400);
  }
  if ((all || d.has("log")) && S.tab === "log") renderLog();
  S.dirty = new Set();
}

/* ---------------------------------------------------------------- status & title */

const STATUS = {
  connecting: { text: "Connecting", icon: "spinner" },
  offline: { text: "Offline", icon: "dot" },
  idle: { text: "Ready", icon: "dot" },
  starting: { text: "Starting", icon: "spinner" },
  running: { text: "Live", icon: "live" },
  paused: { text: "Paused", icon: "pause" },
  stopping: { text: "Stopping", icon: "spinner" },
  error: { text: "Error", icon: "error" },
};

function statusIcon(kind) {
  if (kind === "spinner") return el("span", { class: "spinner" });
  if (kind === "dot") return el("span", { class: "dot" });
  if (kind === "live") return el("span", { class: "dot live" });
  if (kind === "pause") { const i = icon("pause"); i.style.color = "var(--orange)"; return i; }
  if (kind === "error") { const i = icon("warn"); i.style.color = "var(--red)"; return i; }
  if (kind === "server") { const i = icon("warn"); i.style.color = "var(--orange)"; return i; }
  return el("span");
}

function renderStatus() {
  let st = state();
  let info = STATUS[st] || STATUS.idle;
  if (st === "idle" && S.health && S.health.ok === false) info = { text: "Server offline", icon: "server" };
  $("statusIcon").replaceChildren(statusIcon(info.icon));
  $("navStatus").replaceChildren(statusIcon(info.icon));
  $("statusText").textContent = info.text;
  document.title = st === "running" ? "Lumine · Live" : st === "paused" ? "Lumine · Paused" : "Lumine";
}

function renderTitle() {
  const settings = S.settings || {};
  const game = (S.session && S.session.game && active()) ? S.session.game : settings.game;
  const { name, lang } = gameName(game);
  const parts = [name];
  if (lang) parts.push(lang);
  if (settings.frame_size) parts.push(settings.frame_size.replace("x", "×"));
  if (S.session && S.session.demo) parts.push("Demo");
  $("titleSub").textContent = parts.join(" · ");
}

/* ---------------------------------------------------------------- transport */

const BUTTONS = {
  task: { text: "Task", cls: "neutral", label: "Change task", run: () => openTaskSheet() },
  start: { text: "Start", cls: "go", label: "Start Lumine2", run: () => startRun() },
  stop: { text: "Stop", cls: "neutral", label: "Stop Lumine2", run: () => stopRun() },
  pause: { text: "Pause", cls: "hold", label: "Pause Lumine2", run: () => pauseRun() },
  resume: { text: "Resume", cls: "go", label: "Resume Lumine2", run: () => resumeRun() },
  wait: { text: "", cls: "neutral", label: "Please wait", spinner: true, disabled: true },
};

function setButton(button, spec, disabled) {
  button.className = `round ${spec.cls}`;
  button.replaceChildren(spec.spinner ? el("span", { class: "spinner" }) : spec.text);
  button.setAttribute("aria-label", spec.label);
  button.disabled = !!(disabled || spec.disabled);
  button.onclick = spec.run || null;
}

function renderControls() {
  const st = state();
  const left = $("leftBtn"), right = $("rightBtn");
  const offline = st === "offline" || st === "connecting";
  if (st === "idle" || st === "error" || offline) {
    setButton(left, BUTTONS.task, offline);
    setButton(right, BUTTONS.start, offline);
  } else if (st === "stopping") {
    setButton(left, BUTTONS.stop, true);
    setButton(right, BUTTONS.wait);
  } else if (st === "paused") {
    setButton(left, BUTTONS.stop);
    setButton(right, BUTTONS.resume);
  } else {
    setButton(left, BUTTONS.stop);
    setButton(right, BUTTONS.pause);
  }
}

async function command(fn, optimistic) {
  const previous = S.session && { ...S.session };
  if (optimistic && S.session) { Object.assign(S.session, optimistic); invalidate("status", "controls", "live", "clock"); }
  try {
    await fn();
  } catch (err) {
    if (previous) { S.session = previous; invalidate("status", "controls", "live", "clock"); }
    toast(err.message, "bad", "warn");
  }
}

function startRun(instruction) {
  return command(() => post("/api/start", instruction ? { instruction } : {}), { state: "starting" });
}
function pauseRun() {
  return command(async () => { await post("/api/pause"); toast("Paused", "warn", "pause"); },
    { state: "paused", paused_by: "console", paused_since: now() });
}
function resumeRun() {
  return command(async () => { await post("/api/resume"); toast("Resumed", "ok", "play"); }, { state: "running", paused_by: null });
}
function stopRun() {
  return command(() => post("/api/stop"), { state: "stopping" });
}

function waitFor(predicate, timeout) {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const check = () => {
      if (predicate()) return resolve();
      if (Date.now() - started > timeout) return reject(new Error("Lumine2 did not stop in time"));
      setTimeout(check, 120);
    };
    check();
  });
}

/* ---------------------------------------------------------------- clock */

function activeSeconds() {
  const s = S.session;
  if (!s || !s.started_at) return 0;
  let end = now();
  let paused = s.paused_total || 0;
  if (s.paused_since) paused += end - s.paused_since;
  return end - s.started_at - paused;
}

function rate() {
  const steps = S.steps;
  if (steps.length < 3) return null;
  const last = steps[steps.length - 1];
  let first = null, count = 0;
  for (let k = steps.length - 1; k >= 0; k--) {
    if (last.t - steps[k].t > 20) break;
    first = steps[k]; count++;
  }
  if (!first || count < 3 || last.t <= first.t) return null;
  return (count - 1) / (last.t - first.t);
}

function renderClock() {
  const st = state();
  const s = S.session;
  const showTime = s && s.started_at && st !== "connecting";
  $("clock").textContent = showTime ? fmtClock(activeSeconds()) : "0:00";
  const last = S.steps[S.steps.length - 1];
  const steps = last ? last.i + 1 : 0;
  let sub;
  if (st === "running") {
    const hz = rate();
    sub = `${nf.format(steps)} steps${hz ? ` · ${hz.toFixed(1)} Hz` : ""}`;
  } else if (st === "paused") {
    sub = s.paused_by === "mouse" ? "Paused while you use the mouse" : `Paused · ${nf.format(steps)} steps`;
  } else if (st === "starting") {
    sub = "Connecting to the model…";
  } else if (st === "stopping") {
    sub = "Releasing keys…";
  } else if (st === "error") {
    sub = "Stopped with an error";
  } else if (st === "idle" && steps) {
    sub = `Last run · ${nf.format(steps)} steps`;
  } else {
    sub = st === "offline" ? "Console offline" : "Ready";
  }
  $("clockSub").textContent = sub;
}
setInterval(() => { if (active()) invalidate("clock"); }, 500);

/* ---------------------------------------------------------------- live view */

function lastWithFrame() {
  for (let k = S.steps.length - 1; k >= 0; k--) if (S.steps[k].frame) return S.steps[k];
  return null;
}

let frameLoading = false, frameWanted = null;
function showFrame(step) {
  if (!step) return;
  frameWanted = step;
  if (!frameLoading) loadFrame();
}
function loadFrame() {
  const step = frameWanted;
  frameWanted = null;
  if (!step) return;
  frameLoading = true;
  const url = frameUrl(step);
  const img = new Image();
  img.onload = () => {
    const live = $("liveFrame");
    live.src = url;
    live.hidden = false;
    S.shown = step;
    frameLoading = false;
    invalidate("live", "chips");
    if (frameWanted) loadFrame();
  };
  img.onerror = () => { frameLoading = false; if (frameWanted) loadFrame(); };
  img.src = url;
}

function renderLive() {
  const st = state();
  const hasFrame = !$("liveFrame").hidden;
  const viewport = $("viewport");
  viewport.classList.toggle("paused", st === "paused");
  $("vpPaused").hidden = st !== "paused";
  if (st === "paused") {
    $("pausedSub").textContent = S.session.paused_by === "mouse"
      ? "You have the mouse · resumes when you stop" : "Inputs released · memory kept";
    clearHud();
  }
  const showEmpty = !hasFrame || st === "starting" && !S.steps.length;
  $("vpEmpty").hidden = !showEmpty;
  $("vpTop").hidden = showEmpty;
  $("vpHud").hidden = showEmpty || st !== "running";
  if (showEmpty) {
    let title = "Not running", sub = "Open the game on your PC, then press Start.";
    if (st === "starting") { title = "Starting…"; sub = "Connecting to the model and focusing the game."; }
    else if (st === "error") { title = "Stopped with an error"; sub = (S.session && S.session.error) || ""; }
    else if (st === "offline") { title = "Console offline"; sub = "Make sure the console is still running on your PC."; }
    else if (st === "connecting") { title = "Connecting…"; sub = ""; }
    else if (st === "idle" && S.health && S.health.ok === false) { title = "Model server unreachable"; sub = S.health.error || "Check the server URL in Settings."; }
    $("vpEmptyTitle").textContent = title;
    $("vpEmptySub").textContent = sub;
  }
  $("vpHelp").hidden = !(showEmpty && ["idle", "error", "offline"].includes(st));
  if (st !== "running") clearHud();
}

function renderChips() {
  const shown = S.shown;
  if (!shown) return;
  $("chipStep").textContent = `Step ${nf.format(shown.i + 1)}`;
  $("chipLat").textContent = fmtMs(shown.lat);
  $("chipThink").hidden = !(shown.think && shown.t && now() - shown.t < 8);
}

let hudTimer = null;
function clearHud() {
  clearTimeout(hudTimer);
  $("hudKeys").replaceChildren();
  $("stickDot").style.transform = "";
  $("wheelTag").hidden = true;
}

function animateHud(step) {
  if (state() !== "running" || !step.act || !step.act.length) return;
  clearTimeout(hudTimer);
  let dx = 0, dy = 0, wheel = 0;
  for (const [[x, y, w]] of step.act) { dx += x; dy += y; wheel += w; }
  const mag = Math.hypot(dx, dy);
  const r = mag ? Math.min(1, Math.log1p(mag) / Math.log1p(600)) * 17 : 0;
  $("stickDot").style.transform = mag ? `translate(${(dx / mag) * r}px, ${(dy / mag) * r}px)` : "";
  const tag = $("wheelTag");
  tag.hidden = !wheel;
  if (wheel) tag.textContent = wheel > 0 ? `▲${wheel}` : `▼${-wheel}`;
  let k = 0;
  const tick = () => {
    const keys = step.act[k][1];
    $("hudKeys").replaceChildren(...keys.slice(0, 6).map((key) => el("span", { class: "keycap glass on", text: keyLabel(key) })));
    k += 1;
    if (k < step.act.length) hudTimer = setTimeout(tick, 33);
  };
  tick();
}

let captionTimer = null;
function showCaption(step) {
  let caption = $("vpCaption");
  if (!caption) {
    caption = el("div", { class: "vp-caption glass", id: "vpCaption" });
    $("viewport").append(caption);
  }
  caption.replaceChildren(icon("spark"), el("span", { text: step.thought }));
  caption.hidden = false;
  caption.classList.remove("out");
  clearTimeout(captionTimer);
  captionTimer = setTimeout(() => caption.classList.add("out"), 9000);
}

/* ---------------------------------------------------------------- task */

function currentInstruction() {
  const s = S.session, settings = S.settings || {};
  if (s && active() && s.instruction) return s.instruction;
  if (settings.instruction) return settings.instruction;
  const defaults = settings.defaults || {};
  return defaults[settings.game] || "";
}

function renderTask() {
  const text = currentInstruction();
  const node = $("taskText");
  node.textContent = text || "Default task for this game";
  node.classList.toggle("placeholder", !text);
  const info = ((S.settings || {}).game_info || {})[promptGame()];
  $("promptState").textContent = info && info.prompt_edited ? "Edited" : "";
  if (!$("promptSheet").hidden) renderPromptSheet();  // a run started or stopped meanwhile
}

function openTaskSheet() {
  const settings = S.settings || {};
  const input = $("taskInput");
  input.value = currentInstruction();
  const running = active();
  $("taskGo").textContent = running ? "Restart" : "Start";
  $("taskNote").textContent = running
    ? "Restarting gives Lumine2 a fresh memory for the new task."
    : "Lumine2 plays toward this goal on its own. Keep it short, like a quest objective.";
  const defaults = settings.defaults || {};
  const suggestions = [];
  const add = (text, note) => { if (text && !suggestions.some((s) => s.text === text)) suggestions.push({ text, note }); };
  add(defaults[settings.game], "Default for this game");
  for (const text of settings.recent || []) add(text, "Recent");
  const list = $("suggestions");
  list.replaceChildren(...suggestions.map((s) => el("button", {
    class: "row suggestion tap", onclick: () => { input.value = s.text; autosize(input); input.focus(); },
  }, el("span", { class: "row-label" }, s.text, el("span", { class: "row-sub", text: s.note })))));
  list.parentElement.hidden = !suggestions.length;
  openSheet($("taskSheet"));
  autosize(input);
}

function autosize(textarea) {
  textarea.style.height = "auto";
  textarea.style.height = `${Math.min(260, textarea.scrollHeight + 2)}px`;
}

async function stopAndWait() {
  if (!active()) return;
  await post("/api/stop");
  await waitFor(() => ["idle", "error"].includes(state()), 20000);
}

async function submitTask() {
  const text = $("taskInput").value.trim();
  const button = $("taskGo");
  button.disabled = true;
  try {
    await stopAndWait();
    closeSheet($("taskSheet"));
    await startRun(text || undefined);
  } catch (err) {
    toast(err.message, "bad", "warn");
  } finally {
    button.disabled = false;
  }
}

/* ---------------------------------------------------------------- tabs */

function selectTab(name, focus) {
  S.tab = name;
  localStorage.setItem("lumine.tab", name);
  const tabs = $("tabs");
  for (const button of tabs.querySelectorAll("button")) {
    const on = button.dataset.tab === name;
    button.setAttribute("aria-selected", on);
    button.tabIndex = on ? 0 : -1;
    if (on && focus) button.focus();
    $(`panel-${button.dataset.tab}`).hidden = !on;
  }
  moveThumb(tabs);
  invalidate(name, name === "stats" ? "stats-now" : null);
  if (name === "log") requestAnimationFrame(() => { const log = $("log"); log.scrollTop = log.scrollHeight; });
}

function moveThumb(seg) {
  const thumb = seg.querySelector(".seg-thumb");
  const selected = seg.querySelector('[aria-selected="true"], [aria-checked="true"]');
  if (!thumb || !selected) return;
  thumb.style.width = `${selected.offsetWidth}px`;
  thumb.style.transform = `translateX(${selected.offsetLeft - 2}px)`;
}

$("tabs").addEventListener("click", (e) => {
  const button = e.target.closest("button[data-tab]");
  if (button) selectTab(button.dataset.tab);
});
$("tabs").addEventListener("keydown", (e) => {
  if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
  const names = [...$("tabs").querySelectorAll("button")].map((b) => b.dataset.tab);
  const index = names.indexOf(S.tab) + (e.key === "ArrowRight" ? 1 : -1);
  selectTab(names[(index + names.length) % names.length], true);
});

/* ---------------------------------------------------------------- thoughts */

function emptyState(iconName, title, text) {
  return el("div", { class: "empty" }, icon(iconName), el("strong", { text: title }), text);
}

function thumbImage(step) {
  const img = el("img", { class: "thumb", alt: "", loading: "lazy", decoding: "async" });
  if (step.frame) {
    img.src = frameUrl(step);
    img.onerror = () => { img.removeAttribute("src"); };
  }
  return img;
}

function renderThoughts() {
  const thoughts = S.steps.filter((s) => s.think && s.thought).reverse().slice(0, 80);
  const root = $("thoughts");
  if (!thoughts.length) {
    root.replaceChildren(emptyState("bubble", "No thoughts yet",
      "When Lumine2 stops to think, its reasoning appears here with the frame it was looking at."));
    return;
  }
  const key = thoughts.map((s) => s.i).join(",");
  if (root.dataset.key === key) return;
  root.dataset.key = key;
  root.replaceChildren(...thoughts.map((step, n) => el("button", {
    class: `thought${n === 0 ? " latest" : ""}`, onclick: () => openStep(step),
    "aria-label": `Thought at step ${step.i + 1}`,
  }, thumbImage(step), el("div", {},
    el("p", { class: "thought-text", text: step.thought }),
    el("div", { class: "thought-meta", text: `Step ${nf.format(step.i + 1)} · ${fmtTime(step.t)} · ${fmtMs(step.lat)}` })))));
}

/* ---------------------------------------------------------------- steps */

function unionKeys(step) {
  const keys = [];
  for (const [, ks] of step.act || []) for (const k of ks) if (!keys.includes(k)) keys.push(k);
  return keys;
}

function mouseArrow(step) {
  let dx = 0, dy = 0;
  for (const [[x, y]] of step.act || []) { dx += x; dy += y; }
  if (!dx && !dy) return null;
  const arrow = icon("arrow", "mouse-arrow");
  arrow.style.transform = `rotate(${Math.atan2(dy, dx)}rad)`;
  arrow.setAttribute("aria-label", `Mouse ${dx}, ${dy}`);
  return arrow;
}

function stepTag(step) {
  if (step.err) return el("span", { class: "step-tag err" }, icon("warn"), "Error");
  if (step.status === "discarded") return el("span", { class: "step-tag skip" }, icon("skip"), "Skipped");
  if (step.think) return el("span", { class: "step-tag think" }, icon("spark"), "Thought");
  return null;
}

function stepRow(step) {
  const keys = unionKeys(step);
  const caps = keys.slice(0, 4).map((k) => el("span", { class: "mini-cap", text: keyLabel(k) }));
  if (keys.length > 4) caps.push(el("span", { class: "mini-cap more", text: `+${keys.length - 4}` }));
  return el("button", { class: "row tap", onclick: () => openStep(step), "aria-label": `Step ${step.i + 1}` },
    el("span", { class: "step-no", text: `#${nf.format(step.i + 1)}` }),
    el("span", { class: "step-acts" }, caps, mouseArrow(step), stepTag(step)),
    el("span", { class: `step-lat${step.lat > BUDGET_MS ? " slow" : ""}`, text: fmtMs(step.lat) }),
    icon("chev", "chev"));
}

function renderSteps() {
  const root = $("steps");
  if (!S.steps.length) {
    root.classList.remove("list");
    root.replaceChildren(emptyState("list", "No steps yet", "Every step the model takes is listed here, newest first."));
    return;
  }
  root.classList.add("list");
  const rows = S.steps.slice(-S.stepsLimit).reverse().map(stepRow);
  if (S.steps.length > S.stepsLimit) {
    rows.push(el("button", { class: "row list-more tap", onclick: () => { S.stepsLimit += 200; invalidate("steps"); } },
      `Show ${Math.min(200, S.steps.length - S.stepsLimit)} more`));
  }
  root.replaceChildren(...rows);
}

/* ---------------------------------------------------------------- stats */

function windowStats() {
  const recent = S.steps.slice(-300);
  const action = recent.filter((s) => !s.think && !s.err && typeof s.lat === "number");
  const lats = action.map((s) => s.lat).sort((a, b) => a - b);
  const thoughts = S.steps.filter((s) => s.think).length;
  const last = S.steps[S.steps.length - 1];
  return {
    recent, action,
    median: quantile(lats, 0.5),
    p95: quantile(lats, 0.95),
    within: lats.length ? lats.filter((v) => v <= BUDGET_MS).length / lats.length : null,
    hz: rate(),
    steps: last ? last.i + 1 : 0,
    thoughts,
    span: S.steps.length,
  };
}

function tile(label, value, unit, sub) {
  return el("div", { class: "tile" },
    el("div", { class: "tile-label", text: label }),
    el("div", { class: "tile-value" }, value, unit ? el("small", { text: unit }) : null),
    sub ? el("div", { class: "tile-sub", text: sub }) : null);
}

function renderStats() {
  const root = $("stats");
  if (!S.steps.length) {
    root.replaceChildren(emptyState("list", "Nothing to measure yet", "Timing appears here once Lumine2 is playing."));
    return;
  }
  const w = windowStats();
  const hero = el("div", { class: "card hero" },
    el("div", { class: "hero-label", text: "Median step time" }),
    el("div", { class: "hero-value" }, w.median === null ? "—" : nf.format(Math.round(w.median)), el("small", { text: "ms" })),
    el("div", { class: "hero-sub", text: `p95 ${fmtMs(w.p95)} · last ${nf.format(w.action.length)} action steps` }));
  const every = w.thoughts ? Math.round(w.span / w.thoughts) : null;
  const tiles = el("div", { class: "tiles" },
    tile("Within 200 ms", w.within === null ? "—" : `${Math.round(w.within * 100)}`, "%", "Action steps"),
    tile("Rate", w.hz ? w.hz.toFixed(1) : "—", "Hz", "Last 20 s"),
    tile("Steps", nf.format(w.steps), null, "This run"),
    tile("Thoughts", nf.format(w.thoughts), null, every ? `About every ${nf.format(every)} steps` : `Last ${nf.format(w.span)} steps`));
  const chart = latencyCard(w);
  root.replaceChildren(hero, tiles, chart, breakdownCard(w), memoryCard(),
    el("div", { class: "list" }, el("button", { class: "row link tap", onclick: () => selectTab("steps") },
      el("span", { class: "row-label", text: "View every step as a table" }), icon("chev", "chev"))));
  chart.draw();
}

function niceStep(range) {
  for (const step of [25, 50, 100, 200, 250, 500, 1000]) if (range / step <= 5) return step;
  return 2000;
}

function latencyCard(w) {
  const card = el("div", { class: "card chart-card" },
    el("div", { class: "chart-title", text: "Step time" }),
    el("div", { class: "chart-sub", text: `Last ${nf.format(w.recent.length)} steps, milliseconds` }),
    el("div", { class: "legend" },
      el("span", { class: "legend-item" }, el("span", { class: "sw-line", style: "background:var(--c1)" }), "Action step"),
      el("span", { class: "legend-item" }, el("span", { class: "sw-dot", style: "background:var(--c2)" }), "Thinking step")));
  const wrap = el("div", { class: "chart-wrap" });
  card.append(wrap);
  card.draw = () => drawLatency(wrap, w, card);
  return card;
}

function drawLatency(wrap, w, card) {
  const width = Math.max(260, wrap.clientWidth), height = 190;
  const m = { l: 36, r: 10, t: 10, b: 24 };
  const data = w.recent.filter((s) => typeof s.lat === "number" && !s.err);
  if (data.length < 2) { wrap.replaceChildren(el("div", { class: "chart-note", text: "Collecting data…" })); return; }
  const actionMax = Math.max(0, ...data.filter((s) => !s.think).map((s) => s.lat));
  const thinkMax = Math.max(0, ...data.filter((s) => s.think).map((s) => s.lat));
  // Scale to the action steps (the 200 ms budget is what matters); a thinking
  // step far above them is drawn as a marker on the top edge instead.
  let top = Math.max(250, actionMax * 1.12);
  if (thinkMax && thinkMax <= top * 1.6) top = Math.max(top, thinkMax * 1.08);
  const tick = niceStep(top);
  top = Math.ceil(top / tick) * tick;
  const i0 = data[0].i, i1 = data[data.length - 1].i;
  const x = (i) => m.l + ((i - i0) / Math.max(1, i1 - i0)) * (width - m.l - m.r);
  const y = (v) => m.t + (1 - Math.min(v, top) / top) * (height - m.t - m.b);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img",
    "aria-label": `Step time for the last ${data.length} steps. Median ${Math.round(w.median || 0)} ms.` });
  for (let v = 0; v <= top; v += tick) {
    root.append(svg("line", { x1: m.l, x2: width - m.r, y1: y(v), y2: y(v), style: "stroke:var(--grid)", "stroke-width": 1 }));
    root.append(svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", text: v }));
  }
  let budgetLabel = null;
  if (BUDGET_MS < top) {
    root.append(svg("line", { x1: m.l, x2: width - m.r, y1: y(BUDGET_MS), y2: y(BUDGET_MS), style: "stroke:var(--axis)", "stroke-width": 1, "stroke-dasharray": "4 3" }));
    budgetLabel = svg("text", { x: m.l + 6, y: y(BUDGET_MS) - 6, class: "halo", text: "200 ms budget" });
  }
  root.append(svg("text", { x: m.l, y: height - 6, text: `#${nf.format(i0 + 1)}` }));
  root.append(svg("text", { x: width - m.r, y: height - 6, "text-anchor": "end", text: `#${nf.format(i1 + 1)}` }));
  let path = "", prev = null;
  for (const s of data) {
    if (s.think) continue;
    const gap = prev !== null && s.i - prev > 12;
    path += `${path && !gap ? "L" : "M"}${x(s.i).toFixed(1)},${y(s.lat).toFixed(1)}`;
    prev = s.i;
  }
  root.append(svg("path", { d: path, fill: "none", style: "stroke:var(--c1)", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  if (budgetLabel) root.append(budgetLabel);  // above the line, with a halo
  let pinned = false;
  for (const s of data) {
    if (!s.think) continue;
    if (s.lat > top) {
      pinned = true;
      const cx = x(s.i), cy = m.t + 1;
      root.append(svg("path", { d: `M${cx},${cy - 5}L${cx + 5},${cy + 4}L${cx - 5},${cy + 4}Z`,
        style: "fill:var(--c2);stroke:var(--card)", "stroke-width": 2, "stroke-linejoin": "round" }));
    } else {
      root.append(svg("circle", { cx: x(s.i), cy: y(s.lat), r: 4, style: "fill:var(--c2);stroke:var(--card)", "stroke-width": 2 }));
    }
  }
  const cross = svg("line", { y1: m.t, y2: height - m.b, style: "stroke:var(--axis)", "stroke-width": 1, opacity: 0 });
  const focus = svg("circle", { r: 5, style: "stroke:var(--card)", "stroke-width": 2, opacity: 0 });
  root.append(cross, focus);
  const tip = el("div", { class: "tooltip", style: "opacity:0" });
  wrap.replaceChildren(root, tip);
  if (pinned) card.append(el("div", { class: "chart-note", text: "▲ Thinking steps above the scale sit on the top edge; touch one for its time." }));

  const hit = svg("rect", { x: m.l, y: 0, width: width - m.l - m.r, height, fill: "transparent" });
  root.append(hit);
  let current = null;
  const move = (event) => {
    const box = root.getBoundingClientRect();
    const px = ((event.clientX - box.left) / box.width) * width;
    let best = null, dist = Infinity;
    for (const s of data) { const d = Math.abs(x(s.i) - px); if (d < dist) { dist = d; best = s; } }
    if (!best) return;
    current = best;
    const cx = x(best.i), cy = y(best.lat);
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("opacity", 1);
    focus.setAttribute("cx", cx); focus.setAttribute("cy", cy); focus.setAttribute("opacity", 1);
    focus.setAttribute("style", `fill:${best.think ? "var(--c2)" : "var(--c1)"};stroke:var(--card)`);
    tip.replaceChildren(
      el("div", {}, el("b", { text: `Step ${nf.format(best.i + 1)}` })),
      el("div", { class: "tip-row" }, el("span", { class: best.think ? "sw-dot" : "sw-line", style: `background:${best.think ? "var(--c2)" : "var(--c1)"}` }),
        `${best.think ? "Thinking" : "Action"} · ${fmtMs(best.lat)}`),
      best.prefill !== null && best.prefill !== undefined
        ? el("div", { style: "color:var(--label-2)", text: `Prefill ${fmtMs((best.prefill || 0) + (best.pre || 0))} · decode ${fmtMs(best.decode)}` }) : null);
    const scale = box.width / width;
    const left = Math.min(Math.max(cx * scale - tip.offsetWidth / 2, 0), box.width - tip.offsetWidth);
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(0, cy * scale - tip.offsetHeight - 14)}px`;
    tip.style.opacity = 1;
  };
  const leave = () => {
    S.chartHover = false;
    cross.setAttribute("opacity", 0); focus.setAttribute("opacity", 0); tip.style.opacity = 0;
  };
  root.addEventListener("pointerenter", () => { S.chartHover = true; });
  root.addEventListener("pointermove", (e) => { S.chartHover = true; move(e); });
  root.addEventListener("pointerdown", move);
  root.addEventListener("pointerleave", leave);
  root.addEventListener("pointercancel", leave);
  root.addEventListener("click", () => { if (current && current.think) openStep(current); });
}

function breakdownCard(w) {
  const withMetrics = w.action.filter((s) => typeof s.prefill === "number").slice(-100);
  const card = el("div", { class: "card chart-card" },
    el("div", { class: "chart-title", text: "Where the time goes" }));
  if (!withMetrics.length) {
    card.append(el("div", { class: "chart-sub", text: "Update the model server to see the prefill and decode split." }));
    return card;
  }
  const avg = (f) => withMetrics.reduce((sum, s) => sum + f(s), 0) / withMetrics.length;
  const prefill = avg((s) => s.prefill + (s.pre || 0));
  const decode = avg((s) => s.decode || 0);
  const other = Math.max(0, avg((s) => s.lat) - prefill - decode);
  const total = prefill + decode + other;
  card.append(el("div", { class: "chart-sub", text: `Average of the last ${withMetrics.length} action steps · ${fmtMs(total)}` }));
  const parts = [
    { name: "Prefill (vision + prompt)", value: prefill, color: "var(--c1)" },
    { name: "Decode", value: decode, color: "var(--c2)" },
    { name: "Network & overhead", value: other, color: "var(--c3)" },
  ];
  card.append(stackBar(parts, total), el("div", { class: "legend" }, parts.map((p) =>
    el("span", { class: "legend-item" }, el("span", { class: "sw-box", style: `background:${p.color}` }), p.name,
      el("span", { class: "val", text: fmtMs(p.value) })))));
  return card;
}

function stackBar(parts, total) {
  return el("div", { class: "stackbar", role: "img",
    "aria-label": parts.map((p) => `${p.name} ${Math.round(p.value)} ms`).join(", ") },
  parts.filter((p) => p.value > 0).map((p) => {
    const share = p.value / total;
    return el("span", { style: `flex:${share} 1 0;background:${p.color}`, text: share > 0.14 ? Math.round(p.value) : "" });
  }));
}

function memoryCard() {
  let kv = null;
  for (let k = S.steps.length - 1; k >= 0 && kv === null; k--) if (typeof S.steps[k].kv === "number") kv = S.steps[k].kv;
  const max = S.health && S.health.max_len;
  const card = el("div", { class: "card chart-card" },
    el("div", { class: "chart-title", text: "Context memory" }),
    el("div", { class: "chart-sub", text: "Tokens of game history the model is holding. A new task starts it fresh." }));
  if (kv === null) {
    card.append(el("div", { class: "chart-note", text: "Shown once the model server reports it." }));
    return card;
  }
  const share = max ? Math.min(1, kv / max) : null;
  const meter = el("div", { class: "meter", role: "meter", "aria-valuemin": 0, "aria-valuemax": max || kv, "aria-valuenow": kv,
    "aria-label": "Context memory used" }, el("span", { style: `width:${share === null ? 100 : Math.max(1, share * 100)}%` }));
  card.append(meter, el("div", { class: "meter-labels" },
    el("span", { text: `${fmtTokens(kv)} tokens` }),
    el("span", { text: max ? `${Math.round(share * 100)}% of ${fmtTokens(max)}` : "" })));
  return card;
}

/* ---------------------------------------------------------------- log */

let logRendered = 0;
function renderLog() {
  const root = $("log");
  const stick = root.scrollHeight - root.scrollTop - root.clientHeight < 40;
  if (!S.logs.length) {
    root.replaceChildren(el("div", { class: "empty", text: "Nothing logged yet." }));
    logRendered = 0;
    return;
  }
  root.replaceChildren(...S.logs.map((line) => el("div", { class: `log-line ${line.level}` },
    el("span", { class: "log-time", text: new Date(line.t * 1000).toLocaleTimeString([], { hour12: false }) }),
    el("span", { class: "log-text", text: line.text }))));
  logRendered = S.logs.length;
  if (stick) root.scrollTop = root.scrollHeight;
}

$("copyLog").addEventListener("click", async () => {
  const text = S.logs.map((l) => `${new Date(l.t * 1000).toLocaleTimeString([], { hour12: false })}  ${l.text}`).join("\n");
  try { await navigator.clipboard.writeText(text); toast("Log copied", "ok", "checkcircle"); }
  catch (_) { toast("Copy isn't available here", "warn", "warn"); }
});

/* ---------------------------------------------------------------- step detail */

function openStep(step) {
  $("stepTitle").textContent = `Step ${nf.format(step.i + 1)}`;
  const body = $("stepBody");
  const parts = [];
  if (step.frame) {
    const img = el("img", { class: "detail-frame", alt: `Frame the model saw at step ${step.i + 1}`, src: frameUrl(step) });
    img.onerror = () => img.replaceWith(el("div", { class: "group-footer", text: "This frame is no longer kept. The console keeps recent frames and those of thinking steps." }));
    parts.push(img);
  }
  if (step.thought) {
    parts.push(el("div", { class: "quote" }, el("div", { class: "badge" }, icon("spark"), "Thought"), el("div", { text: step.thought })));
  }
  if (step.err) {
    parts.push(el("div", { class: "quote" }, el("div", { class: "badge" }, icon("warn"), "Error"), el("div", { text: step.err })));
  }
  parts.push(section("Actions · 6 slices of 33 ms", actionRoll(step)));
  parts.push(section("Timing", timingList(step)));
  if (step.raw) parts.push(section("Raw model output", el("pre", { class: "code", text: step.raw })));
  body.replaceChildren(...parts);
  body.scrollTop = 0;
  openSheet($("stepSheet"));
}

function section(title, content) {
  return el("section", {}, el("div", { class: "group-header", text: title }), content);
}

function actionRoll(step) {
  const act = step.act || [];
  if (!act.length) return el("div", { class: "roll" }, el("div", { class: "chart-note", text: "No action in this step." }));
  const keys = unionKeys(step);
  const grid = el("div", { class: "roll-grid" });
  grid.append(el("span"), ...act.map((_, k) => el("span", { class: "hdr", text: `${Math.round(k * 33.3)}` })));
  for (const key of keys) {
    grid.append(el("span", { class: "key", text: keyLabel(key) }));
    for (const [, ks] of act) grid.append(el("span", { class: `cell${ks.includes(key) ? " on" : ""}`, title: ks.includes(key) ? `${keyLabel(key)} held` : "" }));
  }
  const rows = [["Mouse x", 0], ["Mouse y", 1], ["Wheel", 2]];
  for (const [name, axis] of rows) {
    if (axis === 2 && !act.some(([m]) => m[2])) continue;
    grid.append(el("span", { class: "key", style: "text-transform:none;font-weight:500;color:var(--label-2)", text: name }));
    for (const [mouse] of act) grid.append(el("span", { class: `num${mouse[axis] ? "" : " zero"}`, text: mouse[axis] }));
  }
  const note = keys.length ? null : el("div", { class: "chart-note", text: "No keys held in this step." });
  return el("div", { class: "roll" }, grid, note);
}

function timingList(step) {
  const rows = [];
  const row = (label, value) => rows.push(el("div", { class: "row" }, el("span", { class: "row-label", text: label }), el("span", { class: "row-value tabular", text: value })));
  row("Total (request to reply)", fmtMs(step.lat));
  if (typeof step.prefill === "number") {
    row("Prefill (vision + prompt)", fmtMs(step.prefill + (step.pre || 0)));
    row("Decode", fmtMs(step.decode));
    row("Network & overhead", fmtMs(Math.max(0, step.lat - step.prefill - (step.pre || 0) - (step.decode || 0))));
  } else if (typeof step.srv === "number") {
    row("On the server", fmtMs(step.srv));
    row("Network & overhead", fmtMs(Math.max(0, step.lat - step.srv)));
  }
  if (typeof step.act_ms === "number") row("Action played for", fmtMs(step.act_ms));
  if (typeof step.tin === "number") row("Prompt tokens", `${nf.format(step.tin)}${step.timg ? ` (${nf.format(step.timg)} image)` : ""}`);
  if (typeof step.tout === "number") row("Generated tokens", `${nf.format(step.tout)}${step.dsteps ? ` in ${step.dsteps} passes` : ""}`);
  if (typeof step.accept === "number") row("Draft acceptance", `${Math.round(step.accept * 100)}%`);
  if (typeof step.kv === "number") row("Context length", `${nf.format(step.kv)} tokens`);
  row("Status", (step.status || "—").replace(/_/g, " "));
  row("Received", step.t ? fmtTime(step.t) : "—");
  const list = el("div", { class: "list" }, rows);
  if (typeof step.prefill === "number") {
    const parts = [
      { name: "Prefill", value: step.prefill + (step.pre || 0), color: "var(--c1)" },
      { name: "Decode", value: step.decode || 0, color: "var(--c2)" },
      { name: "Network & overhead", value: Math.max(0, step.lat - step.prefill - (step.pre || 0) - (step.decode || 0)), color: "var(--c3)" },
    ];
    const bar = el("div", { class: "card chart-card", style: "margin-bottom:12px" }, stackBar(parts, parts.reduce((a, p) => a + p.value, 0)),
      el("div", { class: "legend" }, parts.map((p) => el("span", { class: "legend-item" }, el("span", { class: "sw-box", style: `background:${p.color}` }), p.name))));
    return el("div", {}, bar, list);
  }
  return list;
}

/* ---------------------------------------------------------------- settings */

function renderSettings() {
  const settings = S.settings;
  if (!settings) return;
  const input = $("serverInput");
  if (document.activeElement !== input) input.value = settings.server_url || "";
  input.placeholder = settings.server_effective || "https://server:8000/v1/chat/completions";
  $("serverNote").textContent = settings.server_url
    ? "Saved on this PC in console.json."
    : `Empty: using ${settings.server_effective || "MODEL_API_URL"} from the environment.`;
  const running = active();
  const games = settings.games || [];
  const info = settings.game_info || {};
  // By name; a game's custom copies after the built-in one.
  const order = (game) => [gameName(game).name.toLowerCase(), info[game] && info[game].custom ? 1 : 0, gameName(game).lang];
  const sorted = [...games].sort((a, b) => {
    const x = order(a), y = order(b);
    return x[0].localeCompare(y[0]) || x[1] - y[1] || x[2].localeCompare(y[2]);
  });
  $("gameList").replaceChildren(...sorted.map((game) => {
    const { name, lang } = gameName(game);
    const on = game === settings.game;
    const editable = info[game] && info[game].editable;
    return el("div", { class: "row game-row" },
      el("button", { class: "game-pick", role: "radio", "aria-checked": String(on), disabled: running,
        onclick: () => saveSettings({ game }) },
      el("span", { class: "row-label" }, name, lang ? el("span", { class: "row-sub", text: lang }) : null),
      on ? icon("check", "check") : null),
      editable ? el("button", { class: "info-btn", "aria-label": `${name} controls`, onclick: () => openGameSheet(game) }, icon("info")) : null);
  }), el("button", { class: "row link tap", onclick: () => openGameSheet(null) },
    el("span", { class: "row-label", text: "Add Game…" }), icon("plus", "plus")));
  const seg = $("sizeSeg");
  const labels = { "640x360": "360p", "864x480": "480p", "960x540": "540p", "1280x720": "720p" };
  seg.querySelectorAll("button").forEach((b) => b.remove());
  for (const size of settings.frame_sizes || []) {
    seg.append(el("button", { role: "radio", "aria-checked": String(size === settings.frame_size), "aria-label": size.replace("x", " by "),
      disabled: running, onclick: () => saveSettings({ frame_size: size }) }, labels[size] || size));
  }
  requestAnimationFrame(() => moveThumb(seg));
  $("sizeNote").textContent = running
    ? "Locked while the agent runs: Stop it, pick a size, then Start again. 960×540 keeps most steps under 200 ms."
    : "What the model sees. Smaller frames are faster; 960×540 keeps most steps under 200 ms.";
  $("mouseToggle").checked = !!settings.mouse_pause;
  $("mouseToggle").disabled = running;
  const about = [];
  if (S.session && S.session.demo) about.push("Demo mode: frames are replayed, no input is sent.");
  if (running) about.push("Stop the agent to change the game, frame size or mouse setting. Pause keeps them as they are.");
  if (S.session && S.session.log_path) about.push(`Execution log: ${S.session.log_path}`);
  $("aboutNote").textContent = about.join(" ");
  const notes = $("serverHelpInput");
  if (document.activeElement !== notes) { notes.value = settings.server_help || ""; autosize(notes); }
  renderHelpText();
}

// [class, children] for a row showing the model server's health.
function healthView() {
  const h = S.health || {};
  if (h.ok === true) {
    const bits = [h.reasoning === true ? "Reasoning mode" : h.reasoning === false ? "Instant mode" : null,
      h.tp_size ? `${h.tp_size} GPU${h.tp_size > 1 ? "s" : ""}` : null, h.gpu ? h.gpu.replace(/^NVIDIA\s+(GeForce\s+)?/, "") : null].filter(Boolean);
    return ["row-label health ok", [icon("checkcircle"), el("span", {}, `Connected · ${fmtMs(h.ms)}`, el("span", { class: "row-sub", text: bits.join(" · ") }))]];
  }
  if (h.ok === false) {
    return ["row-label health bad", [icon("xcircle"), el("span", {}, "Can't reach the server", el("span", { class: "row-sub", text: h.error || "" }))]];
  }
  if (h.skipped || active()) return ["row-label health ok", [icon("checkcircle"), el("span", { text: "In use by the current run" })]];
  return ["row-label health", [el("span", { class: "spinner" }), "Checking…"]];
}

function renderHealth() {
  for (const id of ["healthRow", "helpHealthRow"]) {
    const [cls, children] = healthView();
    $(id).className = cls;
    $(id).replaceChildren(...children);
  }
  $("testBtn").disabled = active();
  $("helpCheckBtn").disabled = active();
}

async function saveSettings(changes) {
  try {
    await post("/api/settings", changes);
  } catch (err) {
    toast(err.message, "bad", "warn");
  }
}

// QUIET keeps the last result on screen while it checks again, and keeps it
// if the console itself can't be reached.
async function testServer(quiet) {
  if (S.checking) return;
  S.checking = true;
  if (!quiet) { S.health = {}; invalidate("health"); }
  try {
    const response = await fetch("/api/health");
    S.health = await response.json();
  } catch (err) {
    if (!quiet) S.health = { ok: false, error: err.message };
  } finally {
    S.checking = false;
  }
  invalidate("health", "status", "live");
}

// The server is often started after this page was opened (from a launcher on
// another tab or device), so look again when the page comes back into view
// and, while it is unreachable, every 15 s. Never during a run.
function recheckServer() {
  if (S.connected && !active() && document.visibilityState === "visible") testServer(true);
}
setInterval(() => { if (S.health && S.health.ok === false) recheckServer(); }, 15000);

$("serverInput").addEventListener("change", (e) => saveSettings({ server_url: e.target.value }));
$("serverInput").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });
$("testBtn").addEventListener("click", () => testServer());
$("mouseToggle").addEventListener("change", (e) => saveSettings({ mouse_pause: e.target.checked }));
$("settingsBtn").addEventListener("click", () => {
  openSheet($("settingsSheet"));
  requestAnimationFrame(() => autosize($("serverHelpInput")));
  if (!active()) testServer();
});

/* ---------------------------------------------------------------- how to start */

// Text with its http(s) addresses as links that open in a new tab.
function linkify(text) {
  const out = [];
  const re = /https?:\/\/[^\s<>"']+/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    const url = m[0].replace(/[.,;:!?)\]]+$/, "");
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(el("a", { href: url, target: "_blank", rel: "noopener", text: url.replace(/^https?:\/\//, "").replace(/\/$/, "") }));
    last = m.index + url.length;
    re.lastIndex = last;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function renderHelpText() {
  const notes = ((S.settings && S.settings.server_help) || "").trim();
  $("helpServerText").replaceChildren(...(notes ? linkify(notes) : [
    "Lumine2 needs its model server running before you press Start. The status at the top says Server offline until it answers. ",
    "Write how you start yours in Settings under Starting the server, and it will show here.",
  ]));
}

function openHelp() {
  renderHelpText();
  openSheet($("helpSheet"));
  recheckServer();
}

$("helpBtn").addEventListener("click", openHelp);
$("vpHelp").addEventListener("click", openHelp);
$("helpCheckBtn").addEventListener("click", () => testServer());
$("serverHelpInput").addEventListener("input", (e) => autosize(e.target));
$("serverHelpInput").addEventListener("change", (e) => saveSettings({ server_help: e.target.value }));

/* ---------------------------------------------------------------- games */

// Common names people write for keys, and the name the model uses.
const KEY_ALIASES = {
  lmb: "LB", leftclick: "LB", mouse1: "LB", lclick: "LB", rmb: "RB", rightclick: "RB", mouse2: "RB", rclick: "RB",
  mmb: "MB", middleclick: "MB", mouse3: "MB", escape: "Esc", control: "Ctrl", lctrl: "Ctrl", lshift: "Shift",
  lalt: "Alt", return: "Enter", spacebar: "Space", capslock: "Caps", del: "Delete", ins: "Insert", pgup: "PageUp",
  pgdn: "PageDown", pageup: "PageUp", pagedown: "PageDown", arrowup: "Up", arrowdown: "Down", arrowleft: "Left",
  arrowright: "Right", "↑": "Up", "↓": "Down", "←": "Left", "→": "Right", bksp: "Backspace", prtsc: "PrintScreen",
  0: "Zero", 1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight", 9: "Nine",
};
const NOT_KEYS = new Set(["+", "/", "or", "and", "then", "&", "|", "-"]);

// Keys on "Action: keys" lines that the model can't press. Long lines are
// notes, not bindings, and are skipped; so are mouse axes like wheel>0.
function checkControls(text, keyNames) {
  const known = new Set(keyNames.map((k) => k.toLowerCase()));
  const problems = [];
  let bindings = 0;
  text.split("\n").forEach((line, index) => {
    for (const part of line.split(/\s+\/\s+/)) {
      const at = part.indexOf(":");
      if (at < 0) continue;
      const action = part.slice(0, at).trim(), value = part.slice(at + 1).trim();
      if (!action || !value || action.length > 60 || value.length > 60) continue;
      bindings += 1;
      for (let token of value.replace(/\([^)]*\)/g, " ").split(/\s+/)) {
        if (token.length > 1) token = token.replace(/[,;.]+$/, "");
        const lower = token.toLowerCase();
        if (!token || NOT_KEYS.has(lower) || known.has(lower) || /^(wheel|dx|dy)\s*[<>=]/i.test(token)) continue;
        if (problems.length < 6) problems.push({ line: index + 1, token, fix: KEY_ALIASES[lower] });
      }
    }
  });
  return { problems, bindings };
}

function renderKeyCheck() {
  const node = $("gKeyCheck");
  const text = $("gControls").value;
  const { problems, bindings } = checkControls(text, (S.settings || {}).key_names || []);
  if (!text.trim()) { node.replaceChildren(); return; }
  if (!problems.length) {
    node.replaceChildren(el("div", { class: "ok" }, icon("checkcircle"),
      el("span", { text: bindings ? `${bindings} binding${bindings === 1 ? "" : "s"}, every key is one Lumine2 can press.` : "No “Action: keys” lines yet." })));
    return;
  }
  node.replaceChildren(...problems.map((p) => el("div", { class: "bad" }, icon("warn"),
    el("span", {}, `Line ${p.line}: `, el("code", { text: p.token }), " isn't a key Lumine2 can press.",
      p.fix ? [" Use ", el("code", { text: p.fix }), "."] : " Tap Key Names for the list."))));
}

const G = { game: null, custom: false, deleteArmed: false, deleteTimer: null };

async function openGameSheet(game) {
  const settings = S.settings || {};
  G.game = game;
  G.custom = false;
  G.deleteArmed = false;
  let data = { name: "", process_name: "", controls: "", instruction: "" };
  if (game) {
    try {
      const response = await fetch(`/api/game/${encodeURIComponent(game)}`);
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
      data = body;
      G.custom = !!body.custom;
    } catch (err) {
      toast(err.message, "bad", "warn");
      return;
    }
  }
  $("gameTitle").textContent = !game ? "New Game" : data.name;
  $("gameSave").textContent = game && !G.custom ? "Save Copy" : "Save";
  $("gName").value = data.name || "";
  $("gProgram").value = data.process_name || "";
  $("gControls").value = data.controls || "";
  $("gTask").value = data.instruction || "";
  $("gPrograms").replaceChildren();
  $("gPick").hidden = !settings.programs_supported;
  $("gDeleteSection").hidden = !G.custom;
  $("gPromptNote").hidden = !(G.custom && ((settings.game_info || {})[game] || {}).prompt_edited);
  $("gCopyNote").hidden = !game || G.custom;
  resetDelete();
  $("gKeyNames").hidden = true;
  $("gKeysBtn").setAttribute("aria-expanded", "false");
  renderKeyCheck();
  updateGameSave();
  openSheet($("gameSheet"));
  autosize($("gTask"));
}

function updateGameSave() {
  $("gameSave").disabled = !$("gName").value.trim() || !$("gControls").value.trim();
}

async function saveGame() {
  const button = $("gameSave");
  const body = {
    name: $("gName").value.trim(), process_name: $("gProgram").value.trim(),
    controls: $("gControls").value.replace(/\s+$/, ""), instruction: $("gTask").value.trim(),
  };
  if (G.custom) body.game = G.game;
  button.disabled = true;
  try {
    await post("/api/games/save", body);
    closeSheet($("gameSheet"));
    toast(G.custom ? "Game saved" : `${body.name} added`, "ok", "checkcircle");
  } catch (err) {
    toast(err.message, "bad", "warn");
  } finally {
    updateGameSave();
  }
}

function resetDelete() {
  clearTimeout(G.deleteTimer);
  G.deleteArmed = false;
  const button = $("gDelete");
  button.classList.remove("confirm");
  button.querySelector(".row-label").textContent = "Delete Game";
}

async function deleteGame() {
  if (!G.deleteArmed) {
    G.deleteArmed = true;
    const button = $("gDelete");
    button.classList.add("confirm");
    button.querySelector(".row-label").textContent = "Tap Again to Delete";
    G.deleteTimer = setTimeout(resetDelete, 3500);
    return;
  }
  resetDelete();
  try {
    await post("/api/games/delete", { game: G.game });
    closeSheet($("gameSheet"));
    toast("Game deleted", "ok", "checkcircle");
  } catch (err) {
    toast(err.message, "bad", "warn");
  }
}

async function pickProgram() {
  const list = $("gPrograms");
  list.replaceChildren(el("div", { class: "row note" }, el("span", { class: "spinner" }), "Looking for open windows…"));
  try {
    const response = await fetch("/api/windows");
    const body = await response.json();
    if (!body.supported) throw new Error(body.error || "Only available on Windows");
    if (!body.programs.length) {
      list.replaceChildren(el("div", { class: "row note", text: "No game windows found. Open the game, then try again." }));
      return;
    }
    list.replaceChildren(...body.programs.map((p) => el("button", { class: "row tap", onclick: () => {
      $("gProgram").value = p.process;
      if (!$("gName").value.trim()) $("gName").value = p.title;
      list.replaceChildren();
      updateGameSave();
    } }, el("span", { class: "row-label" }, el("span", { class: "mono-inline", text: p.process }), el("span", { class: "row-sub", text: p.title })))));
  } catch (err) {
    list.replaceChildren(el("div", { class: "row note", text: `Can't list programs: ${err.message}` }));
  }
}

function toggleKeyNames() {
  const grid = $("gKeyNames");
  const open = grid.hidden;
  grid.hidden = !open;
  $("gKeysBtn").setAttribute("aria-expanded", String(open));
  if (open && !grid.childElementCount) {
    grid.replaceChildren(...((S.settings || {}).key_names || []).map((key) => el("button", {
      type: "button", title: `Insert ${key}`, onclick: () => insertKey(key),
    }, key)));
  }
}

function insertKey(key) {
  const area = $("gControls");
  const start = area.selectionStart ?? area.value.length, end = area.selectionEnd ?? start;
  const before = area.value.slice(0, start);
  const pad = before && !/[\s:]$/.test(before) ? " " : before.endsWith(":") ? " " : "";
  area.setRangeText(pad + key, start, end, "end");
  area.focus({ preventScroll: true });
  renderKeyCheck();
  updateGameSave();
}

$("gameSave").addEventListener("click", saveGame);
$("gDelete").addEventListener("click", deleteGame);
$("gPick").addEventListener("click", pickProgram);
$("gKeysBtn").addEventListener("click", toggleKeyNames);
$("gControls").addEventListener("input", () => { renderKeyCheck(); updateGameSave(); });
$("gName").addEventListener("input", updateGameSave);
$("gTask").addEventListener("input", (e) => autosize(e.target));

/* ---------------------------------------------------------------- game prompt */

// The game's whole prompt, before the mode and task. An edited prompt is kept
// on the PC in games/prompts/ and replaces the original until restored.
const P = { game: null, saved: "", original: "", edited: false, max: 16000, path: "", draft: null,
  resetArmed: false, resetTimer: null };
const TIPS = /^\*\*(Tips|提示)\*\*[ \t]*$/m;
const normalizePrompt = (text) => text.replace(/\r\n?/g, "\n").trim();

function promptGame() {
  return (S.session && active() && S.session.game) || (S.settings || {}).game;
}

function applyPrompt(data) {
  Object.assign(P, { game: data.game, saved: data.text, original: data.original, edited: data.edited,
    max: data.max_length || P.max, path: data.path || "" });
}

async function openPromptSheet() {
  const game = promptGame();
  if (!game) return;
  let data;
  try {
    const response = await fetch(`/api/prompt/${encodeURIComponent(game)}`);
    data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  } catch (err) {
    toast(err.message, "bad", "warn");
    return;
  }
  applyPrompt(data);
  const { name, lang } = gameName(game);
  $("promptHeader").textContent = lang ? `${name} · ${lang}` : name;
  // Unsaved edits survive an accidental swipe-down, unless the prompt changed meanwhile.
  const draft = P.draft;
  $("promptInput").value = draft && draft.game === game && draft.saved === data.text ? draft.text : data.text;
  resetPromptRestore();
  openSheet($("promptSheet"));
  renderPromptSheet();
  sizePrompt();
}

function checkPrompt(text) {
  const problems = [];
  if (!text) problems.push("The prompt is empty. Restore the original instead.");
  else {
    if (!text.includes("<|action_start|>")) problems.push("The output format is missing. Lumine2 needs it to answer with key presses.");
    if (/\*\*\s*(operating mode|运行模式)\s*\*\*/i.test(text)) problems.push("The mode and task are added after this prompt. Remove this copy so they don't appear twice.");
    if (text.length > P.max) problems.push(`${nf.format(text.length)} characters; the limit is ${nf.format(P.max)}.`);
  }
  return problems;
}

function renderPromptSheet() {
  const text = normalizePrompt($("promptInput").value);
  const problems = checkPrompt(text);
  const blocking = !text || text.length > P.max;
  const node = $("promptCheck");
  if (problems.length) {
    node.replaceChildren(...problems.map((p) => el("div", { class: "bad" }, icon("warn"), el("span", { text: p }))));
  } else {
    node.replaceChildren(el("div", { class: "ok" }, icon("checkcircle"),
      el("span", { text: text === P.original ? "Same as the original prompt." : "Changed from the original prompt." })));
  }
  $("promptSave").disabled = blocking || text === P.saved;
  $("promptTips").hidden = TIPS.test(text);
  const running = active() && S.session && S.session.game === P.game;
  $("promptRunSection").hidden = !running;
  $("promptRestart").disabled = blocking;
  $("promptResetSection").hidden = !P.edited;
  $("promptPath").textContent = P.edited ? `Your edited prompt is saved on this PC as ${P.path} in the client folder.` : "";
}

function sizePrompt() {
  const area = $("promptInput");
  const body = area.closest(".sheet-body");
  const top = body.scrollTop;
  area.style.height = "auto";
  area.style.height = `${area.scrollHeight + 2}px`;
  body.scrollTop = top;
}

function onPromptInput() {
  P.draft = { game: P.game, saved: P.saved, text: $("promptInput").value };
  sizePrompt();
  renderPromptSheet();
}

function addTips() {
  const area = $("promptInput");
  const heading = /_(cn|zh)$/.test(P.game || "") ? "**提示**" : "**Tips**";
  area.value = `${area.value.replace(/\s+$/, "")}\n\n${heading}\n- `;
  area.focus({ preventScroll: true });
  area.setSelectionRange(area.value.length, area.value.length);
  onPromptInput();
  const body = area.closest(".sheet-body");
  body.scrollTop += area.getBoundingClientRect().bottom - body.getBoundingClientRect().bottom + 96;
}

async function savePrompt(restart) {
  const text = normalizePrompt($("promptInput").value);
  const buttons = [$("promptSave"), $("promptRestart")];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    let message = "Prompt saved";
    if (text !== P.saved) {
      const data = await post("/api/prompts/save", { game: P.game, text });
      applyPrompt(data.prompt);
      if (!data.prompt.edited) message = "Back to the original prompt";
    }
    P.draft = null;
    closeSheet($("promptSheet"));
    if (restart) {
      toast("Restarting with the new prompt", "ok", "checkcircle");
      await stopAndWait();
      await startRun((S.session && S.session.instruction) || undefined);
    } else {
      toast(active() ? `${message}. It applies when Lumine2 restarts.` : message, "ok", "checkcircle");
    }
  } catch (err) {
    toast(err.message, "bad", "warn");
  } finally {
    renderPromptSheet();
  }
}

function resetPromptRestore() {
  clearTimeout(P.resetTimer);
  P.resetArmed = false;
  const button = $("promptReset");
  button.classList.remove("confirm");
  button.querySelector(".row-label").textContent = "Restore Original Prompt";
}

async function restorePrompt() {
  if (!P.resetArmed) {
    P.resetArmed = true;
    const button = $("promptReset");
    button.classList.add("confirm");
    button.querySelector(".row-label").textContent = "Tap Again to Restore";
    P.resetTimer = setTimeout(resetPromptRestore, 3500);
    return;
  }
  resetPromptRestore();
  try {
    const data = await post("/api/prompts/reset", { game: P.game });
    applyPrompt(data.prompt);
    P.draft = null;
    $("promptInput").value = data.prompt.text;
    sizePrompt();
    renderPromptSheet();
    toast("Original prompt restored", "ok", "checkcircle");
  } catch (err) {
    toast(err.message, "bad", "warn");
  }
}

$("promptBtn").addEventListener("click", openPromptSheet);
$("promptInput").addEventListener("input", onPromptInput);
$("promptTips").addEventListener("click", addTips);
$("promptSave").addEventListener("click", () => savePrompt(false));
$("promptRestart").addEventListener("click", () => savePrompt(true));
$("promptReset").addEventListener("click", restorePrompt);
// Cancel throws the edits away; a swipe or a tap outside keeps them for next time.
$("promptSheet").querySelector(".sheet-head [data-close]").addEventListener("click", () => { P.draft = null; });
window.addEventListener("resize", () => { if (!$("promptSheet").hidden) sizePrompt(); });

/* ---------------------------------------------------------------- sheets */

let openSheets = [];
let lastFocus = null;

function openSheet(sheet) {
  if (openSheets.includes(sheet)) return;
  if (!openSheets.length) lastFocus = document.activeElement;
  openSheets.push(sheet);
  const scrim = $("scrim");
  scrim.hidden = false;
  sheet.hidden = false;
  sheet.style.transform = "";
  document.body.classList.add("sheet-open");
  // A segmented control measured while its sheet was hidden has a zero-width thumb.
  sheet.querySelectorAll(".segmented").forEach(moveThumb);
  requestAnimationFrame(() => requestAnimationFrame(() => {
    scrim.classList.add("open");
    sheet.classList.add("open");
    const focusable = sheet.querySelector("textarea, input, [data-close]");
    if (focusable && !matchMedia("(pointer: coarse)").matches) focusable.focus({ preventScroll: true });
  }));
}

function closeSheet(sheet) {
  if (!openSheets.includes(sheet)) return;
  openSheets = openSheets.filter((s) => s !== sheet);
  sheet.classList.remove("open");
  sheet.style.transform = "";
  if (!openSheets.length) {
    $("scrim").classList.remove("open");
    document.body.classList.remove("sheet-open");
    if (lastFocus && lastFocus.focus) lastFocus.focus({ preventScroll: true });
  }
  setTimeout(() => {
    if (!sheet.classList.contains("open")) sheet.hidden = true;
    if (!openSheets.length) $("scrim").hidden = true;
  }, 420);
}

$("scrim").addEventListener("click", () => openSheets.length && closeSheet(openSheets[openSheets.length - 1]));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && openSheets.length) { closeSheet(openSheets[openSheets.length - 1]); return; }
  const typing = e.target.closest && e.target.closest("input, textarea, [contenteditable]");
  if (e.key === " " && !typing && !openSheets.length && !e.target.closest("button")) {
    e.preventDefault();
    const st = state();
    if (st === "running" || st === "starting") pauseRun();
    else if (st === "paused") resumeRun();
  }
});
for (const sheet of document.querySelectorAll(".sheet")) {
  sheet.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) closeSheet(sheet); });
  // Drag the header down to dismiss, like a native sheet.
  const head = sheet.querySelector(".sheet-head");
  let startY = null, dy = 0;
  head.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button") || matchMedia("(min-width: 720px)").matches) return;
    startY = e.clientY; dy = 0;
    head.setPointerCapture(e.pointerId);
    sheet.classList.add("dragging");
  });
  head.addEventListener("pointermove", (e) => {
    if (startY === null) return;
    dy = Math.max(0, e.clientY - startY);
    sheet.style.transform = `translateY(${dy}px)`;
  });
  const end = () => {
    if (startY === null) return;
    startY = null;
    sheet.classList.remove("dragging");
    if (dy > 110) closeSheet(sheet);
    else sheet.style.transform = "";
  };
  head.addEventListener("pointerup", end);
  head.addEventListener("pointercancel", end);
}

$("taskBtn").addEventListener("click", openTaskSheet);
$("taskGo").addEventListener("click", submitTask);
$("taskInput").addEventListener("input", (e) => autosize(e.target));
$("taskInput").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submitTask(); });

/* ---------------------------------------------------------------- toast */

let toastTimer = null;
function toast(text, kind, iconName) {
  const node = $("toast");
  node.className = `toast ${kind || ""}`;
  node.replaceChildren(icon(iconName || "checkcircle"), el("span", { text }));
  requestAnimationFrame(() => node.classList.add("show"));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove("show"), kind === "bad" ? 4200 : 1800);
}

/* ---------------------------------------------------------------- nav bar */

const titleObserver = new IntersectionObserver(([entry]) => {
  $("navbar").classList.toggle("scrolled", !entry.isIntersecting);
}, { rootMargin: "-44px 0px 0px 0px" });
titleObserver.observe($("largeTitle"));

window.addEventListener("resize", () => {
  moveThumb($("tabs"));
  moveThumb($("sizeSeg"));
  if (S.tab === "stats") invalidate("stats", "stats-now");
});

/* ---------------------------------------------------------------- go */

selectTab(["thoughts", "steps", "stats", "log"].includes(S.tab) ? S.tab : "thoughts");
renderControls();
connect();
setInterval(() => invalidate("chips"), 1000);
