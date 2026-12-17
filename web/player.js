"use strict";
const $ = (s) => document.querySelector(s);
const video = $("#video"), stage = $("#stage"), player = $("#player"), jpEl = $("#jp"), enEl = $("#en"),
  romEl = $("#romaji"), popup = $("#popup"), overlay = $("#overlay");

// Phones (no mouse): tap a word for the dictionary (it pauses; tap the picture to go on), tap the picture to show or
// hide the controls, drag along the bar to seek. Held upright, the subtitles sit under the picture (layout()).
const touch = matchMedia("(hover: none) and (pointer: coarse)").matches;
player.classList.toggle("touch", touch);

// ------------------------------------------------------------------ settings (per browser)
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};
const opts = Object.assign({ furigana: true, romaji: false, english: "always", lineStop: false, hoverPause: true, speed: 1 },
  store.get("opts", {}));
const ENGLISH_MODES = ["always", "paused", "off"];
const ENGLISH_LABEL = { always: "English", paused: "English: on pause", off: "English: off" };

function applyOpts() {
  player.classList.toggle("furigana", opts.furigana);
  player.classList.toggle("romaji", opts.romaji);
  player.classList.toggle("en-off", opts.english === "off");
  player.classList.toggle("en-paused", opts.english === "paused");
  document.querySelectorAll(".tog").forEach((b) => {
    const k = b.dataset.opt;
    b.classList.toggle("on", k === "english" ? opts.english !== "off" : !!opts[k]);
    if (k === "english") b.textContent = ENGLISH_LABEL[opts.english];
  });
  video.playbackRate = opts.speed;
  $("#speed").textContent = `${opts.speed}×`;
  store.set("opts", opts);
}

function toggle(k) {
  if (k === "english") opts.english = ENGLISH_MODES[(ENGLISH_MODES.indexOf(opts.english) + 1) % 3];
  else opts[k] = !opts[k];
  applyOpts();
  const names = { furigana: "Furigana", romaji: "Romaji", lineStop: "Line by line", hoverPause: "Hover pauses" };
  toast(k === "english" ? ENGLISH_LABEL[opts.english] : `${names[k]}: ${opts[k] ? "on" : "off"}`);
}

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 1300);
}

// ------------------------------------------------------------------ library
const fmt = (s) => { s = Math.max(0, Math.floor(s || 0)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

// Watch progress lives on the server (shared by the app and any browser).
const progress = {
  all: {},
  async load() { try { this.all = await (await fetch("/api/progress")).json(); } catch { this.all = {}; } return this.all; },
  get(id) { return this.all[id] || null; },
  save(id, t, d) {
    if (!id || !d) return;
    this.all[id] = { t, d, at: Date.now() / 1000 };
    fetch(`/api/progress/${id}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ t, d }) }).catch(() => {});
  },
};

// ------------------------------------------------------------------ episode
let ep = null, lines = [], english = [], colors = {}, curLine = -1, stopAt = null, lineStopDone = -1, saveTimer;

// ------------------------------------------------------------------ full screen
// In the Mac app, full screen is the window's own (as with the green button): under WebKit's element
// full screen there, clicks stopped reaching the controls. In a browser it's the usual element full screen.
const nativeApp = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.kikitori;
let appFullscreen = false;  // reported by the app
const isFullscreen = () => !!document.fullscreenElement || appFullscreen;
function fullscreen() {
  if (nativeApp) nativeApp.postMessage("toggleFullScreen");
  else if (document.fullscreenElement) document.exitFullscreen();
  else if (document.fullscreenEnabled) stage.requestFullscreen({ navigationUI: "hide" }).then(() => {
    // a phone turns the picture sideways for full screen
    if (touch && screen.orientation && screen.orientation.lock) screen.orientation.lock("landscape").catch(() => {});
  }).catch(() => {});
}
// An iPhone has no full screen for a page (opened from the Home Screen, it fills the screen anyway)
if (!nativeApp && !document.fullscreenEnabled) $("#fs").classList.add("hidden");

// ------------------------------------------------------------------ event log
// What happens in the player (keys, clicks, play/pause, full screen, video stalls, page freezes,
// errors) goes to logs/server.log with the episode and video time, so odd behaviour can be traced.
function logEvent(ev, detail = "") {
  const body = { at: Date.now(), ev, detail: String(detail), ep: ep && ep.id, t: ep ? video.currentTime : null,
    fs: isFullscreen() };
  fetch("/api/log", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    keepalive: true }).catch(() => {});
}
window.addEventListener("error", (e) => logEvent("page error", `${e.message} (${e.filename}:${e.lineno})`));
window.addEventListener("unhandledrejection", (e) => logEvent("page error", e.reason && e.reason.message || e.reason));
document.addEventListener("fullscreenchange", () => logEvent(document.fullscreenElement ? "full screen on" : "full screen off"));
document.addEventListener("fullscreenerror", () => logEvent("full screen refused"));
document.addEventListener("visibilitychange", () => { lastFrame = null; logEvent(`page ${document.visibilityState}`); });
video.addEventListener("play", () => logEvent("play"));
video.addEventListener("pause", () => logEvent("pause"));
video.addEventListener("error", () => { if (ep && video.error) logEvent("video error", `${video.error.code} ${video.error.message || ""}`); });
video.addEventListener("stalled", () => { if (ep) logEvent("video stalled", "data stopped arriving"); });
// buffering: note waits that are long enough to notice
let waitStart = null, waitTimer;
video.addEventListener("waiting", () => {
  waitStart = performance.now();
  clearTimeout(waitTimer);
  waitTimer = setTimeout(() => logEvent("buffering", "waiting 2s+ for video data"), 2000);
});
const endWait = (playing) => {
  clearTimeout(waitTimer);
  const s = waitStart === null ? 0 : (performance.now() - waitStart) / 1000;
  if (playing && s > 0.5) logEvent("buffered", `video waited ${s.toFixed(1)}s for data`);
  waitStart = null;
};
video.addEventListener("playing", () => endWait(true));
video.addEventListener("pause", () => endWait(false));
video.addEventListener("emptied", () => endWait(false));
// freezes: the page normally draws every frame; a long gap means it (or the app) was stuck
let lastFrame = null;
function checkFrame(now) {
  if (lastFrame !== null && now - lastFrame > 500 && document.visibilityState === "visible")
    logEvent("freeze", `page didn't draw for ${((now - lastFrame) / 1000).toFixed(1)}s`);
  lastFrame = now;
}

let playedSent = false;
async function openEpisode(id) {
  player.classList.remove("hidden");
  ep = await (await fetch(`/api/episode/${id}`)).json();
  playedSent = false;
  await progress.load();
  // lineAt() looks lines up by start time; older study tracks can list a few out of order
  lines = ep.lines.slice().sort((a, b) => a.start - b.start); english = ep.english || []; colors = ep.speakers || {};
  $("#ep-title").textContent = `${ep.show} · ${ep.title}`;
  document.title = `${ep.title} · Kikitori`;
  curLine = -1;
  video.src = `/video/${id}`;
  const pos = progress.get(id) || store.get(`pos:${id}`, null);
  logEvent("open", `${ep.show} · ${ep.title}${pos ? ` (resume ${fmt(pos.t)})` : ""}`);
  video.addEventListener("loadedmetadata", () => {
    if (pos && pos.t > 5 && pos.t < video.duration - 10) video.currentTime = pos.t;
    $("#dur").textContent = fmt(video.duration);
    $("#seek-lines").innerHTML = lines.map((l) => `<i style="left:${(l.start / video.duration) * 100}%"></i>`).join("");
    layout();
  }, { once: true });
  applyOpts();
  clearInterval(saveTimer);
  saveTimer = setInterval(() => {
    if (!ep || video.paused) return;
    progress.save(ep.id, video.currentTime, video.duration);
    // finished (90%+): mark it watched in Jellyfin too
    if (!playedSent && video.duration && video.currentTime / video.duration > 0.9) {
      playedSent = true;
      fetch(`/api/played/${ep.id}`, { method: "POST" }).catch(() => {});
    }
  }, 3000);
}

function closeEpisode() {
  if (ep) logEvent("close");
  if (ep && video.duration) progress.save(ep.id, video.currentTime, video.duration);
  player.classList.add("hidden");
  video.pause();
  video.removeAttribute("src");
  video.load();
  ep = null; lines = []; english = [];
  hidePopup();
}

// The overlay matches the actual picture area (letterboxing excluded), so text scales with the video.
function layout() {
  const W = stage.clientWidth, H = stage.clientHeight;
  const vw = video.videoWidth || 16, vh = video.videoHeight || 9;
  // A phone held upright: the picture across the top, the subtitles in the space under it, sized to the screen's
  // width instead of the (small) picture's height, and the controls always showing.
  const below = touch && H > W;
  player.classList.toggle("below", below);
  if (below) {
    const top = $(".topbar").offsetHeight, bottom = $(".bottombar").offsetHeight;
    const h = Math.max(0, Math.min((vh * W) / vw, H - top - bottom - 180));
    Object.assign(video.style, { top: `${top}px`, height: `${h}px`, bottom: "auto" });
    Object.assign(overlay.style, { left: "0px", top: `${top + h}px`, width: `${W}px`,
      height: `${Math.max(0, H - top - h - bottom)}px` });
    document.documentElement.style.setProperty("--u", `${W * 0.0095}px`);
    return;
  }
  Object.assign(video.style, { top: "", height: "", bottom: "" });
  const scale = Math.min(W / vw, H / vh);
  const w = vw * scale, h = vh * scale;
  Object.assign(overlay.style, { left: `${(W - w) / 2}px`, top: `${(H - h) / 2}px`, width: `${w}px`, height: `${h}px` });
  document.documentElement.style.setProperty("--u", `${h / 100}px`);
  // how far the bottom controls reach into the picture: on a phone the subtitles rise above them while they show
  player.style.setProperty("--lift", `${Math.max(0, $(".bottombar").offsetHeight - (H - h) / 2)}px`);
}
window.addEventListener("resize", layout);
document.addEventListener("fullscreenchange", () => setTimeout(layout, 50));

// ------------------------------------------------------------------ subtitle rendering
function lineAt(t) {
  // last line that has started (with a small lead-in), as long as it's still on screen
  let lo = 0, hi = lines.length - 1, idx = -1;
  while (lo <= hi) { const m = (lo + hi) >> 1; if (lines[m].start - 0.15 <= t) { idx = m; lo = m + 1; } else hi = m - 1; }
  if (idx < 0) return -1;
  const l = lines[idx], next = lines[idx + 1];
  if (t <= l.end) return idx;
  // lines can overlap (two people at once): when a short line inside a longer one ends, go back to the longer one
  for (let k = idx - 1; k >= 0 && lines[k].start > t - 30; k--) if (t <= lines[k].end) return k;
  const linger = next ? Math.min(1.0, next.start - 0.15 - l.end) : 1.0;
  return t <= l.end + Math.max(0.25, linger) ? idx : -1;
}

function rubyHTML(chunks) {
  return chunks.map(([b, rt]) => (rt ? `<ruby>${esc(b)}<rt>${esc(rt)}</rt></ruby>` : esc(b))).join("");
}

function renderLine(i) {
  curLine = i;
  hidePopup();
  if (i < 0) { jpEl.innerHTML = ""; romEl.innerHTML = ""; jpEl.className = ""; return; }
  const l = lines[i];
  const c = (l.spk && colors[l.spk]) || "#ffffff";
  jpEl.className = l.song ? "song" : "";
  jpEl.innerHTML = l.words.map((w, j) =>
    `<span class="w${w.punct ? " punct" : ""}${w.gap ? " gap" : ""}" data-j="${j}" style="--c:${c}">${w.ruby ? rubyHTML(w.ruby) : esc(w.t)}</span>`
  ).join("");
  romEl.innerHTML = l.words.filter((w) => !w.punct).map((w) => `<span data-j="${l.words.indexOf(w)}">${esc(w.rom)}</span>`).join(" ");
  jpEl.title = l.spk ? l.spk : "";
}

let lastEn = null;
function renderEnglish(t) {
  const act = english.filter((e) => e.start <= t && t <= e.end).map((e) => e.text);
  const s = act.join(" / ");
  if (s !== lastEn) { enEl.textContent = s; lastEn = s; }
}

function tick(now) {
  requestAnimationFrame(tick);
  checkFrame(now);
  if (!ep) return;
  const t = video.currentTime;
  if (stopAt !== null && t >= stopAt) { logEvent("word done"); video.pause(); stopAt = null; }
  const i = lineAt(t);
  // line-by-line mode: pause at the end of each line (once)
  if (opts.lineStop && !video.paused && curLine >= 0 && stopAt === null && lineStopDone !== curLine) {
    const l = lines[curLine];
    if (t >= l.end + 0.12) { lineStopDone = curLine; logEvent("line done"); video.pause(); return; }
  }
  if (i !== curLine && !(video.paused && popupOpen())) renderLine(i);
  if (curLine >= 0) {
    const l = lines[curLine];
    const spans = jpEl.children;
    for (let j = 0; j < l.words.length; j++) {
      const w = l.words[j], el = spans[j];
      if (!el || w.punct) continue;
      const said = t >= w.end, now = t >= w.start && t < w.end;
      el.classList.toggle("said", said);
      el.classList.toggle("now", now);
      if (now) el.style.setProperty("--p", ((t - w.start) / (w.end - w.start)).toFixed(3));
    }
    if (opts.romaji) for (const r of romEl.children) {
      const w = l.words[+r.dataset.j];
      r.classList.toggle("now", t >= w.start && t < w.end);
    }
  }
  renderEnglish(t);
  $("#time").textContent = fmt(t);
  $("#seek-fill").style.width = `${video.duration ? (t / video.duration) * 100 : 0}%`;
}
requestAnimationFrame(tick);

// ------------------------------------------------------------------ word popup
const popupOpen = () => !popup.classList.contains("hidden");
let hoverEl = null;

function hidePopup() {
  popup.classList.add("hidden");
  if (hoverEl) hoverEl.classList.remove("hover");
  hoverEl = null;
}

const SRC_LABEL = { subs: "text from subtitles", "subs-only": "text from subtitles", speech: "heard by speech recognition",
  song: "song lyrics, the same in every episode" };

function showPopup(el) {
  const l = lines[curLine]; if (!l) return;
  const w = l.words[+el.dataset.j]; if (!w || w.punct) return;
  if (hoverEl) hoverEl.classList.remove("hover");
  hoverEl = el; el.classList.add("hover");
  const d = w.dict;
  let h = `<div class="head"><span class="word">${w.ruby ? rubyHTML(w.ruby) : esc(w.t)}</span>
    <span class="rom">${esc(w.rom || "")}</span><button class="play" data-j="${el.dataset.j}">▶ Hear it</button></div>`;
  const conj = w.breakdown && w.breakdown.length > 1 && !(w.proper);
  const head = d && d.head ? d.head : w.base;
  const sub = [];
  if (head && head !== w.t && (conj || /verb|adjective|auxiliary/.test(w.pos))) sub.push(`dictionary form <b>${esc(head)}</b>${d && d.kana && d.kana !== head ? ` (${esc(d.kana)})` : ""}`);
  else if (d && d.head && d.head !== w.t) sub.push(`<b>${esc(d.head)}</b>${d.kana && d.kana !== d.head ? ` (${esc(d.kana)})` : ""}`);
  if (w.pos) sub.push(esc(w.proper && !d ? "name" : w.pos));
  if (sub.length) h += `<div class="base">${sub.join(" · ")}</div>`;
  if (w.note) h += `<div class="note">${esc(w.note)}</div>`;
  const grammarOnly = w.note && /particle|auxiliary/.test(w.pos || "") && !(w.breakdown && w.breakdown.length > 1);
  if (d && d.senses && d.senses.length && !grammarOnly) {
    h += "<ol>" + d.senses.map((s) => `<li>${s.pos && s.pos.length && s.pos[0] ? `<span class="pos">${esc(s.pos.filter(Boolean).join(", "))}</span>` : ""}${esc(s.gloss.join("; "))}</li>`).join("") + "</ol>";
  } else if (w.proper) h += `<div class="proper">A name.</div>`;
  else if (!w.note && !grammarOnly) h += `<div class="proper">Not in the dictionary (could be a name, a sound, or a transcription slip).</div>`;
  if (w.breakdown && w.breakdown.length > 1) {
    h += `<div class="parts">${w.breakdown.map(([t, b, p]) => `<b>${esc(t)}</b>${b && b !== t ? ` (${esc(b)})` : ""}${p ? ` <span>${esc(p)}</span>` : ""}`).join(" + ")}</div>`;
  }
  const q = encodeURIComponent((d && d.head) || w.base || w.t);
  h += `<div class="foot"><a href="https://jisho.org/search/${q}" target="_blank" rel="noopener">Jisho ↗</a>
    <span class="dim">${l.spk ? esc(l.spk) + " · " : ""}${fmt(l.start)} · ${SRC_LABEL[l.src] || SRC_LABEL.speech}</span></div>`;
  popup.innerHTML = h;
  popup.style.maxHeight = "";
  popup.classList.remove("hidden");
  // place above the word, else under it, inside the screen; on a short screen (a phone held sideways) it may cover
  // the line, and a long entry scrolls
  const S = stage.getBoundingClientRect();
  if (popup.getBoundingClientRect().height > S.height - 32) popup.style.maxHeight = `${S.height - 32}px`;
  const r = el.getBoundingClientRect(), pr = popup.getBoundingClientRect();
  let x = r.left + r.width / 2 - pr.width / 2;
  x = Math.max(16, Math.min(S.width - pr.width - 16, x));
  let y = r.top - pr.height - 14;
  if (y < 16) y = r.bottom + 14;
  if (y + pr.height > S.height - 16) y = Math.max(16, S.height - 16 - pr.height);
  popup.style.left = `${x}px`; popup.style.top = `${y}px`;
}

function playWord(j) {
  const w = lines[curLine] && lines[curLine].words[j]; if (!w) return;
  video.currentTime = Math.max(0, w.start - 0.08);
  stopAt = w.end + 0.12;
  lineStopDone = curLine;
  video.play();
}

// Hover pause reacts only to the mouse moving. Pausing raises the subtitles (and can show the English line)
// and playing lowers them, so with the pointer resting near them those shifts alone used to fire
// enter/leave over and over: the video paused and resumed by itself about 3 times a second.
let hoverPaused = false, leaveTimer = null, pointerX = null, pointerY = null;
const pointerMoved = (e) => e.clientX !== pointerX || e.clientY !== pointerY;
document.addEventListener("mousemove", (e) => {
  if (touch) return;
  const moved = pointerMoved(e);
  pointerX = e.clientX; pointerY = e.clientY;
  // a leave caused by the subtitles moving was ignored, so act on it once the mouse moves off them
  if (moved && (hoverPaused || popupOpen()) && !jpEl.contains(e.target) && !popup.contains(e.target)) maybeResume();
}, true);
jpEl.addEventListener("mouseenter", (e) => {
  if (touch) return;
  clearTimeout(leaveTimer);
  if (!pointerMoved(e)) return;  // the line moved under a resting pointer
  if (opts.hoverPause && !video.paused && stopAt === null) { logEvent("hover pause"); video.pause(); hoverPaused = true; }
});
function maybeResume() {
  clearTimeout(leaveTimer);
  leaveTimer = setTimeout(() => {
    if (jpEl.matches(":hover") || popup.matches(":hover")) return;
    hidePopup();
    if (hoverPaused && video.paused) { logEvent("hover resume"); video.play(); }
    hoverPaused = false;
  }, 250);
}
jpEl.addEventListener("mouseleave", (e) => { if (!touch && pointerMoved(e)) maybeResume(); });
popup.addEventListener("mouseleave", (e) => { if (!touch && pointerMoved(e)) maybeResume(); });
popup.addEventListener("mouseenter", () => clearTimeout(leaveTimer));
jpEl.addEventListener("mouseover", (e) => {
  if (touch) return;
  const el = e.target.closest(".w");
  if (el && video.paused && !el.classList.contains("punct")) showPopup(el);
});
jpEl.addEventListener("click", (e) => {
  const el = e.target.closest(".w");
  if (!el || el.classList.contains("punct")) return;
  if (touch) {
    // tap: that word's dictionary entry, with the video paused; tap the word again, or the picture, to go on
    e.stopPropagation();
    if (popupOpen() && hoverEl === el) return closeTapPopup();
    logEvent("tap word", el.textContent);
    if (!video.paused) {
      video.pause(); tapPaused = true;
      setTimeout(() => showPopup(el), 80);  // after pausing raises the subtitles, so it sits over the word
    } else showPopup(el);
    return;
  }
  logEvent("click word", el.textContent); hoverPaused = false; playWord(+el.dataset.j);
});
let tapPaused = false;
function closeTapPopup() {
  hidePopup();
  if (tapPaused && video.paused) video.play();
  tapPaused = false;
}
// a tap anywhere else on the player closes the word's entry (and goes on if the tap paused it)
stage.addEventListener("click", (e) => {
  if (!touch || !popupOpen() || popup.contains(e.target) || jpEl.contains(e.target)) return;
  closeTapPopup();
  if (!e.target.closest("#chrome button, #seek")) e.stopPropagation();  // only that: the controls stay as they were
}, true);
popup.addEventListener("click", (e) => {
  const b = e.target.closest(".play");
  if (b) { logEvent("click hear it"); hoverPaused = false; playWord(+b.dataset.j); }
});

// ------------------------------------------------------------------ controls
function seekLine(delta) {
  const t = video.currentTime;
  let i = curLine >= 0 ? curLine : lines.findIndex((l) => l.start > t) - (delta < 0 ? 1 : 0);
  if (curLine < 0 && delta > 0) i -= 1;
  i = Math.max(0, Math.min(lines.length - 1, i + delta));
  jump(i);
}
function jump(i) {
  stopAt = null; lineStopDone = -1;
  video.currentTime = Math.max(0, lines[i].start - 0.1);
  renderLine(i);
}
function replayLine() {
  const i = curLine >= 0 ? curLine : lineAt(video.currentTime - 1);
  if (i >= 0) { jump(i); video.play(); }
}
function togglePlay() { stopAt = null; hoverPaused = false; tapPaused = false; if (video.paused) { hidePopup(); video.play(); } else video.pause(); }
function speed(d) {
  const steps = [0.5, 0.6, 0.75, 0.85, 1, 1.25];
  let k = steps.indexOf(opts.speed); if (k < 0) k = 4;
  opts.speed = steps[Math.max(0, Math.min(steps.length - 1, k + d))];
  applyOpts(); toast(`Speed ${opts.speed}×`);
}

const PLAY_ICON = '<svg viewBox="0 0 24 24"><path d="M7 4v16l13-8z"/></svg>';
const PAUSE_ICON = '<svg viewBox="0 0 24 24"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>';
$("#play").innerHTML = PLAY_ICON;
video.addEventListener("play", () => { player.classList.remove("paused"); $("#play").innerHTML = PAUSE_ICON; });
video.addEventListener("pause", () => { player.classList.add("paused"); $("#play").innerHTML = PLAY_ICON; if (ep) progress.save(ep.id, video.currentTime, video.duration); });
video.addEventListener("loadeddata", layout);
$("#play").onclick = togglePlay;
$("#prev-line").onclick = () => seekLine(-1);
$("#next-line").onclick = () => seekLine(1);
$("#replay-line").onclick = replayLine;
$("#fs").onclick = fullscreen;
const leavePlayer = () => { if (history.length > 1) history.back(); else location.hash = "#/"; };
$("#back").onclick = leavePlayer;
$("#speed").onclick = () => speed(opts.speed >= 1 ? -1 : 1);
$("#help-btn").onclick = () => $("#help").classList.toggle("hidden");
document.querySelectorAll(".tog").forEach((b) => b.addEventListener("click", () => toggle(b.dataset.opt)));
// a finger can drag along the bar (seeks at most 5 times a second while dragging)
$("#seek").addEventListener("pointerdown", (e) => {
  if (e.pointerType === "mouse" || !video.duration) return;
  const bar = e.currentTarget;
  bar.setPointerCapture(e.pointerId);
  let last = 0;
  const to = (ev, now) => {
    if (!now && performance.now() - last < 200) return;
    last = performance.now();
    const r = bar.getBoundingClientRect();
    stopAt = null; video.currentTime = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * video.duration;
  };
  to(e, true);
  const move = (ev) => to(ev, false);
  const done = (ev) => {
    bar.removeEventListener("pointermove", move);
    bar.removeEventListener("pointerup", done);
    bar.removeEventListener("pointercancel", done);
    if (ev.type === "pointerup") to(ev, true);
    logEvent("drag seek bar", `to ${fmt(video.currentTime)}`);
    wake();
  };
  bar.addEventListener("pointermove", move);
  bar.addEventListener("pointerup", done);
  bar.addEventListener("pointercancel", done);
});
$("#seek").addEventListener("click", (e) => {
  const r = e.currentTarget.getBoundingClientRect();
  stopAt = null; video.currentTime = ((e.clientX - r.left) / r.width) * video.duration;
  logEvent("click seek bar", `to ${fmt(video.currentTime)}`);
});
video.addEventListener("click", () => {
  if (touch && !player.classList.contains("below")) {  // show or hide the controls
    if (stage.classList.contains("idle") || video.paused) wake(); else stage.classList.add("idle");
    return;
  }
  logEvent(touch ? "tap video" : "click video"); togglePlay();
});

document.addEventListener("keydown", (e) => {
  if (!ep || e.metaKey || e.ctrlKey || e.altKey) return;
  if (!$("#help").classList.contains("hidden")) { $("#help").classList.add("hidden"); e.preventDefault(); return; }
  const k = e.key;
  const map = {
    " ": togglePlay, ArrowLeft: () => seekLine(-1), ArrowRight: () => seekLine(1), s: replayLine, ArrowDown: replayLine,
    k: () => toggle("furigana"), r: () => toggle("romaji"), e: () => toggle("english"), p: () => toggle("lineStop"),
    h: () => toggle("hoverPause"), "[": () => speed(-1), "]": () => speed(1), f: fullscreen,
    "?": () => $("#help").classList.toggle("hidden"), Escape: () => { if (appFullscreen) fullscreen(); else if (!document.fullscreenElement) leavePlayer(); },
  };
  const fn = map[k] || map[k.toLowerCase()];
  if (fn) { logEvent("key", k === " " ? "Space" : k); e.preventDefault(); fn(); wake(); }
});

// hide controls + cursor while watching
let idleTimer;
function wake() {
  stage.classList.remove("idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => { if (!video.paused) stage.classList.add("idle"); }, touch ? 4000 : 2500);
}
if (!touch) stage.addEventListener("mousemove", wake);
video.addEventListener("pause", () => { stage.classList.remove("idle"); $("#subs").classList.add("raised"); });
video.addEventListener("play", () => { wake(); $("#subs").classList.remove("raised"); });

window.Player = { open: openEpisode, close: closeEpisode, isOpen: () => !!ep, progress, log: logEvent,
  setAppFullscreen: (on) => { appFullscreen = on; } };

// buttons shouldn't keep keyboard focus (Space would press them again)
document.querySelectorAll("#chrome button").forEach((b) => b.addEventListener("click", () => {
  logEvent("click", b.getAttribute("aria-label") || b.textContent.trim() || b.id);
  b.blur();
  wake();
}));
