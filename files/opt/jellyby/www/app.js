"use strict";

// Surface uncaught errors in the kiosk console with the component tag instead of
// losing them silently (2026-12-12 error-handling batch 3). Console is the only
// channel a kiosk page has; the overlay stays unaffected on success paths.
window.addEventListener("error", (e) => {
  console.error(`[app.js] uncaught: ${e.message} @ ${e.filename}:${e.lineno}:${e.colno}`);
});
window.addEventListener("unhandledrejection", (e) => {
  console.error(`[app.js] unhandled promise rejection: ${e.reason}`);
});

const state = {
  apps: [],
  view: "home",
  editingIndex: -1,
  playOverlay: false,
  form: { name: "", url: "", type: "browser", server: "url", item: "", username: "", password: "" },
  players: {},
  oskTarget: null,
  confirmAction: null,
  net: { interfaces: [], ifaceIdx: 0, mode: "dhcp", confirm: false, synced: false },
  netForm: { address: "", gateway: "", dns: "" },
  media: { app: null, stack: [], items: [], sections: null },
};

const $ = (sel) => document.querySelector(sel);

const APP_TYPES = [
  { value: "mpv", label: "mpv (native HEVC)" },
  { value: "browser", label: "browser tab" },
];
const APP_SERVERS = [
  { value: "url", label: "url" },
  { value: "jellyfin", label: "jellyfin" },
  { value: "emby", label: "emby" },
  { value: "plex", label: "plex" },
];
const OSK_LABELS = {
  name: "Name", url: "URL", item: "Item ID", username: "User", password: "Password",
  "net-address": "Address/CIDR", "net-gateway": "Gateway", "net-dns": "DNS (comma sep.)",
};

async function api(path, opts) {
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const e = new Error(data.error || ("HTTP " + r.status));
    e.status = r.status;
    throw e;
  }
  return data;
}

function showToast(msg, isError) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = isError ? "error" : "";
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => t.classList.add("hidden"), 3500);
}

/* ---------- directional (remote-friendly) navigation ---------- */

function navRoot() {
  if (state.oskTarget) return $("#osk");
  if (state.playOverlay) return $("#play-overlay .play-box");
  if (state.view === "media") return $("#view-media .nav-scope");
  if (state.view === "settings") {
    // While the edit form is open it is a modal: trap focus inside it so the
    // d-pad can reach every field + Save/Cancel and never wanders into the
    // app list / network / system controls behind it.
    if (state.editingIndex >= 0) return $("#app-form");
    return $("#view-settings .nav-scope");
  }
  return $("#tiles");
}

function focusables() {
  const root = navRoot();
  if (!root) return [];
  return [...root.querySelectorAll("button, a[href]")].filter(
    (el) => el.offsetParent !== null && !el.disabled
  );
}

// Focus an element AND scroll it fully into view. On the TV/kiosk the settings
// screen scrolls, so d-pad navigation to controls lower down (Apply network,
// Reboot, Power off, Back) looked "unreachable" because focus moved off-screen
// without the viewport following. Centring the focused control keeps every
// control — especially Apply — visible and reachable with the d-pad.
function focusEl(el) {
  if (!el) return;
  el.focus({ preventScroll: true });
  try {
    el.scrollIntoView({ block: "center", inline: "nearest", behavior: "smooth" });
  } catch (_) {
    el.scrollIntoView(false);
  }
}

function moveFocus(dx, dy) {
  const els = focusables();
  if (!els.length) return;
  const cur = document.activeElement;
  const inList = cur && els.includes(cur);
  const cr = inList ? cur.getBoundingClientRect() : null;
  const cx = cr ? cr.left + cr.width / 2 : window.innerWidth / 2;
  const cy = cr ? cr.top + cr.height / 2 : window.innerHeight / 2;
  let best = null;
  let bestScore = Infinity;
  for (const el of els) {
    if (el === cur) continue;
    const r = el.getBoundingClientRect();
    const vx = r.left + r.width / 2 - cx;
    const vy = r.top + r.height / 2 - cy;
    if (dx && Math.sign(vx) !== dx) continue;
    if (dy && Math.sign(vy) !== dy) continue;
    const primary = dx ? Math.abs(vx) : Math.abs(vy);
    const perp = dx ? Math.abs(vy) : Math.abs(vx);
    if (primary < 4) continue;
    const score = primary + perp * 2.5;
    if (score < bestScore) {
      bestScore = score;
      best = el;
    }
  }
  if (best) { focusEl(best); return; }
  // Fallback: geometric search found nothing in this direction (collinear rows,
  // gaps, or an isolated button). Move linearly in DOM order so navigation is
  // predictable and NOTHING is ever unreachable. Vertical = next/prev element;
  // horizontal falls back to vertical too (single-column sections).
  if (!inList) { focusEl(els[0]); return; }
  const idx = els.indexOf(cur);
  const step = (dy > 0 || dx > 0) ? 1 : -1;
  const next = els[idx + step];
  if (next) focusEl(next);
}

function cycleValue(list, current, dir) {
  const i = list.findIndex((x) => x.value === current);
  const n = list[(i + dir + list.length) % list.length];
  return n.value;
}

function goBack() {
  if (state.oskTarget) {
    closeOsk(false);
    return;
  }
  if (state.playOverlay) {
    hidePlayOverlay();
    return;
  }
  if (state.editingIndex >= 0) {
    cancelForm();
    return;
  }
  if (state.view === "media") {
    mediaBack();
    return;
  }
  if (state.view === "settings") setView("home");
}

// Universal HOME escape. Bound to the red colour button (cec-kbd f2_red ->
// KEY_F2) and, as a keyboard safety net, Ctrl+Home. On THIS launcher page it
// collapses any modal/view straight back to the tiles screen. On any OTHER
// site in the single kiosk tab the home-escape extension catches the same key
// and hard-navigates back here. Together they guarantee the user is NEVER
// stuck: one key always returns to the Jellyby home tiles.
function goHome() {
  if (state.oskTarget) closeOsk(false);
  if (state.playOverlay) { hidePlayOverlay(); return; }
  if (state.editingIndex >= 0) cancelForm();
  // If somehow we are not on the launcher origin, hard-navigate back.
  if (location.pathname !== "/" || location.hostname !== "127.0.0.1") {
    location.href = "http://127.0.0.1:8901/";
    return;
  }
  setView("home");
}

document.addEventListener("keydown", (e) => {
  if (state.oskTarget) {
    // A physically-attached keyboard (USB, phone-as-keyboard, air-mouse) types
    // straight into the field — far faster than d-pad-picking each key.
    if (e.key.startsWith("Arrow")) {
      e.preventDefault();
      const map = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] };
      moveFocus(...map[e.key]);
    } else if (e.key === "Enter") {
      // Enter activates a focused on-screen key, otherwise accepts the field.
      e.preventDefault();
      const el = document.activeElement;
      if (el && el.classList && el.classList.contains("osk-key")) el.click();
      else closeOsk(true);
    } else if (e.key === "Backspace") {
      e.preventDefault();
      oskType("\b");            // delete one char (does NOT close the keyboard)
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeOsk(false);          // Escape cancels
    } else if (e.key === "Home" || e.key === "F2") {
      e.preventDefault();
      goHome();                 // remote HOME (Epson) / red button = universal HOME, even from OSK
    } else if (e.key === " ") {
      e.preventDefault();
      const el = document.activeElement;
      if (el && el.classList && el.classList.contains("osk-key")) el.click();
      else oskType(" ");
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      oskType(e.key);           // printable char from a real keyboard
    }
    return;
  }
  const cur = document.activeElement;
  if (cur && cur.classList && cur.classList.contains("cycle")) {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      cur.dataset.dir = e.key === "ArrowLeft" ? "-1" : "1";
      cur.click();
      return;
    }
  }
  switch (e.key) {
    case "ArrowUp": e.preventDefault(); moveFocus(0, -1); break;
    case "ArrowDown": e.preventDefault(); moveFocus(0, 1); break;
    case "ArrowLeft": e.preventDefault(); moveFocus(-1, 0); break;
    case "ArrowRight": e.preventDefault(); moveFocus(1, 0); break;
    case "Enter":
      // A real keyboard's Enter (and the remote OK, which arrives as Enter)
      // should activate the focused control everywhere, not only inside the
      // on-screen keyboard. Without this, Enter did nothing on the network /
      // settings fields, so a USB keyboard was useless there.
      if (cur && (cur.tagName === "BUTTON" || cur.tagName === "A")) {
        e.preventDefault();
        cur.click();
      }
      break;
    case "Backspace":
    case "Escape":
      e.preventDefault();
      goBack();
      break;
    case "F10":
      e.preventDefault();
      setView(state.view === "home" ? "settings" : "home");
      break;
    case "Home":
    case "F2":
      // Remote HOME button (Epson projector -> cec root_menu -> KEY_HOME) and
      // the red colour button (F2) are both the universal HOME: always return
      // to the tiles screen.
      e.preventDefault();
      goHome();
      break;
    case " ":
      if (cur && cur.tagName === "A") {
        e.preventDefault();
        cur.click();
      }
      break;
    default:
      break;
  }
});

/* ---------- views ---------- */

function setView(view) {
  state.view = view;
  $("#view-home").classList.toggle("hidden", view !== "home");
  $("#view-settings").classList.toggle("hidden", view !== "settings");
  $("#view-media").classList.toggle("hidden", view !== "media");
  $("#view-label").textContent = view;
  if (view === "settings") { state.net.synced = false; refreshStatus(); refreshNet(); }
  const els = focusables();
  if (els.length) els[0].focus();
}

/* ---------- home tiles + launch ---------- */

function renderHome() {
  const grid = $("#tiles");
  grid.innerHTML = "";
  if (!state.apps.length) {
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent = "No apps yet. Press the menu key (or select Settings) to add your Emby / Jellyfin / Plex servers.";
    grid.appendChild(p);
  }
  for (const app of state.apps) {
    if (app.type === "mpv") {
      const b = document.createElement("button");
      b.className = "tile tile-mpv";
      b.type = "button";
      const span = document.createElement("span");
      span.textContent = app.name;
      const badge = document.createElement("em");
      badge.className = "tile-badge";
      badge.textContent = "\u2318 Browse";
      b.title = "Open " + app.name + " library";
      b.appendChild(span);
      b.appendChild(badge);
      b.addEventListener("click", () => openMedia(app));
      grid.appendChild(b);
    } else {
      // Browser tiles navigate the SAME kiosk tab (NOT a new _blank tab).
      // The kiosk is one shared --kiosk Chromium with no tab UI; a second tab
      // would trap the user (the CEC remote cannot switch tabs and app.js's
      // home/back handler does not run on foreign sites). Keeping exactly one
      // tab means the universal HOME key (red / F2, handled by the home-escape
      // extension on foreign pages and by goHome() here) can always return to
      // this launcher. See www/app.js goHome() and extensions/home-escape.
      const a = document.createElement("a");
      a.className = "tile";
      a.href = app.url;
      a.rel = "noopener";
      a.addEventListener("click", (ev) => {
        ev.preventDefault();
        location.href = app.url;   // same-tab navigation
      });
      const span = document.createElement("span");
      span.textContent = app.name;
      a.appendChild(span);
      grid.appendChild(a);
    }
  }
  const gear = document.createElement("button");
  gear.className = "tile tile-settings";
  gear.type = "button";
  gear.textContent = "⚙ Settings";
  gear.addEventListener("click", () => setView("settings"));
  grid.appendChild(gear);
}

function openMedia(app) {
  if (app.type !== "mpv") {
    // Same-tab navigation (see renderHome): never open a second tab.
    location.href = app.url;
    return;
  }
  state.media.app = app;
  state.media.stack = [];
  setView("media");
  loadMedia();
}

/* ---------- media browse (Jellyfin/Emby -> native MPV) ---------- */

function fmtTicks(t) {
  const s = Math.floor(t / 10000000);
  const m = Math.floor(s / 60);
  const h = Math.floor(m / 60);
  const mm = h > 0 ? String(m % 60).padStart(2, "0") : String(m % 60);
  return (h > 0 ? h + ":" + mm : mm) + ":" + String(s % 60).padStart(2, "0");
}

function mediaQ() {
  return "app=" + encodeURIComponent(state.media.app.name);
}

async function loadMedia() {
  const grid = $("#media-grid");
  grid.innerHTML = "";
  const p = document.createElement("p");
  p.className = "hint";
  p.textContent = "loading…";
  grid.appendChild(p);
  const stack = state.media.stack;
  $("#media-crumb").textContent =
    state.media.app.name + (stack.length ? " › " + stack.map((s) => s.name).join(" › ") : "");
  try {
    if (!stack.length) {
      // Top level: native-Jellyfin-style sections (one titled row per content
      // area) from the server's /api/media/home: Continue Watching, Next Up,
      // Latest in <library>, then the Libraries row. If that endpoint is not
      // available (older server.py), fall back to libraries + resume only.
      let sections;
      try {
        const home = await api("/api/media/home?" + mediaQ());
        sections = (home.sections || []).map((s) => ({
          title: s.title,
          items: (s.items || []).map((it) =>
            (!it.isFolder && it.resume > 0) ? Object.assign({ resumed: true }, it) : it),
        })).filter((s) => s.items.length);
      } catch (e) {
        const [libs, res] = await Promise.all([
          api("/api/media/libraries?" + mediaQ()),
          api("/api/media/resume?" + mediaQ()).catch(() => ({ items: [] })),
        ]);
        const resume = [];
        for (const it of (res.items || [])) {
          if (!it.isFolder && it.resume > 0) resume.push(Object.assign({ resumed: true }, it));
        }
        sections = [];
        if (resume.length) sections.push({ title: "Continue Watching", items: resume });
        if ((libs.items || []).length) sections.push({ title: "Libraries", items: libs.items });
      }
      state.media.sections = sections;
      state.media.items = [];
    } else {
      const top = stack[stack.length - 1];
      const data = await api("/api/media/items?" + mediaQ() +
        "&parent=" + encodeURIComponent(top.id) +
        "&type=" + encodeURIComponent(top.type || "") +
        "&series=" + encodeURIComponent(top.series || ""));
      state.media.sections = null;
      state.media.items = data.items || [];
    }
    renderMedia();
  } catch (err) {
    grid.innerHTML = "";
    grid.appendChild(emptyState(err));
  }
}

/* Large, couch-readable empty / error state for the media view.
   Branches on the HTTP status the server set:
     400 -> no credentials yet (sign in)
     502 -> auth failed or server unreachable
     else -> generic. */
function emptyState(err) {
  const app = state.media.app || { name: "this server" };
  const box = document.createElement("div");
  box.className = "empty-state";
  let icon = "\u26a0", title = "Something went wrong", body = "";
  const status = err && err.status;
  const msg = (err && err.message) || "";
  if (status === 400 && /no credentials/i.test(msg)) {
    icon = "\ud83d\udd11";
    title = "Sign in to " + app.name;
    body = "No account is configured yet. Open Settings (Menu key), edit the "
         + app.name + " tile, and enter the username and password for your "
         + app.name + " server.";
  } else if (status === 502 || /auth|unauthor|login|token/i.test(msg)) {
    icon = "\ud83d\udeab";
    title = "Could not reach " + app.name;
    body = "The server rejected the login or could not be reached. Check that "
         + app.name + " is online and that the username, password and server "
         + "address in Settings are correct.";
  } else {
    body = "Could not load the library. Check the server address and your "
         + "account in Settings.";
  }
  const i = document.createElement("div"); i.className = "empty-icon"; i.textContent = icon;
  const h = document.createElement("div"); h.className = "empty-title"; h.textContent = title;
  const p = document.createElement("p"); p.className = "empty-body"; p.textContent = body;
  box.appendChild(i); box.appendChild(h); box.appendChild(p);
  return box;
}

function mediaTile(it) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "media-tile" + (it.resumed ? " resumed" : "");
  if (it.poster) {
    const img = document.createElement("img");
    img.className = "media-poster";
    img.loading = "lazy";
    img.alt = "";
    img.src = "/api/media/poster?" + mediaQ() + "&item=" + encodeURIComponent(it.id);
    img.addEventListener("error", () => img.remove());
    b.appendChild(img);
  }
  const label = document.createElement("span");
  label.className = "media-label";
  label.textContent = (it.resumed ? "▶ " : "") + it.name +
    (it.series ? " · " + it.series : "");
  b.appendChild(label);
  if (!it.isFolder && it.resume > 0) {
    const r = document.createElement("em");
    r.className = "media-resume";
    r.textContent = fmtTicks(it.resume);
    b.appendChild(r);
  }
  b.addEventListener("click", () => mediaSelect(it));
  return b;
}

function mediaEmpty(grid) {
  const box = document.createElement("div");
  box.className = "empty-state";
  const i = document.createElement("div"); i.className = "empty-icon"; i.textContent = "\ud83d\udcfa";
  const h = document.createElement("div"); h.className = "empty-title"; h.textContent = "Nothing here yet";
  const p = document.createElement("p"); p.className = "empty-body";
  p.textContent = "This library is empty. Add media to your server, or press Back to choose another library.";
  box.appendChild(i); box.appendChild(h); box.appendChild(p);
  grid.appendChild(box);
}

function renderMedia() {
  const grid = $("#media-grid");
  grid.innerHTML = "";
  const sections = state.media.sections;
  if (sections) {
    // Top level: native-style titled rows, one per type. The container is a
    // vertical stack of rows (not a grid); each row scrolls horizontally.
    grid.classList.add("media-sectioned");
    grid.classList.remove("media-grid");
    if (!sections.length) { mediaEmpty(grid); return; }
    for (const sec of sections) {
      const wrap = document.createElement("div");
      wrap.className = "media-section";
      const h = document.createElement("h2");
      h.className = "media-section-title";
      h.textContent = sec.title;
      wrap.appendChild(h);
      const row = document.createElement("div");
      row.className = "media-row";
      for (const it of sec.items) row.appendChild(mediaTile(it));
      wrap.appendChild(row);
      grid.appendChild(wrap);
    }
    const els = focusables();
    if (els.length) els[0].focus();
    return;
  }
  // Deeper levels (inside a library / series): the classic wrapping grid.
  grid.classList.add("media-grid");
  grid.classList.remove("media-sectioned");
  if (!state.media.items.length) { mediaEmpty(grid); return; }
  for (const it of state.media.items) grid.appendChild(mediaTile(it));
  const els = focusables();
  if (els.length) els[0].focus();
}

function mediaSelect(it) {
  if (it.isFolder || it.type === "Series" || it.type === "Season") {
    const series = it.type === "Series" ? it.id : (it.series_id || "");
    state.media.stack.push({ id: it.id, name: it.name, type: it.type, series: series });
    loadMedia();
    return;
  }
  playItem(it);
}

async function playItem(it) {
  try {
    const res = await api("/api/media/play", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        app: state.media.app.name,
        item: it.id,
        start: it.resume || 0,
      }),
    });
    if (res.mode === "mpv") {
      showToast("Playing in MPV (native HEVC) — the remote exit key returns here");
    } else {
      // NON-DEAD-END FALLBACK: never navigate this kiosk tab to the media
      // server's own web UI (that stranded the user on its login page with
      // no way back except the CEC home key). Show a Jellyby-owned overlay
      // with a clear "Back to Home" action and auto-return after 10s.
      showPlayOverlay(res.reason || "playback failed");
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

/* ---------- playback fallback overlay (never leave the Jellyby app) ---------- */

const PLAY_OVERLAY_SECONDS = 10;

function showPlayOverlay(reason) {
  state.playOverlay = true;
  $("#play-overlay-reason").textContent =
    "MPV could not play this title (" + reason + "). " +
    "You are still in Jellyby — press Back to Home (or wait) to return to the tiles.";
  $("#play-overlay").classList.remove("hidden");
  $("#play-overlay-count").textContent = String(PLAY_OVERLAY_SECONDS);
  clearInterval(showPlayOverlay._timer);
  let left = PLAY_OVERLAY_SECONDS;
  showPlayOverlay._timer = setInterval(() => {
    left -= 1;
    if (left <= 0) {
      hidePlayOverlay();
      return;
    }
    $("#play-overlay-count").textContent = String(left);
  }, 1000);
  const btn = $("#btn-play-home");
  if (btn) btn.focus();
}

function hidePlayOverlay() {
  if (!state.playOverlay) return;
  state.playOverlay = false;
  clearInterval(showPlayOverlay._timer);
  $("#play-overlay").classList.add("hidden");
  setView("home");
}

function mediaBack() {
  if (state.media.stack.length) {
    state.media.stack.pop();
    loadMedia();
  } else {
    setView("home");
  }
}

/* ---------- settings: apps ---------- */

function renderSettings() {
  const list = $("#apps-list");
  list.innerHTML = "";
  state.apps.forEach((app, i) => {
    const row = document.createElement("div");
    row.className = "app-row";
    const info = document.createElement("div");
    info.className = "app-info";
    const name = document.createElement("div");
    name.className = "app-name";
    name.textContent = app.name + "  [" + app.type + (app.server !== "url" ? "/" + app.server : "") + "]";
    const url = document.createElement("div");
    url.className = "app-url";
    url.textContent = app.url;
    info.appendChild(name);
    info.appendChild(url);
    const tag = document.createElement("div");
    tag.className = "app-tag";
    if (isExample(app)) {
      tag.classList.add("warn");
      tag.textContent = "example \u2014 edit me";
    } else if (wantsCreds(app)) {
      const has = state.players[app.name] && state.players[app.name].hasCredentials;
      tag.classList.add(has ? "ok" : "warn");
      tag.textContent = has ? "signed in" : "sign-in needed";
    }
    if (tag.textContent) info.appendChild(tag);
    const edit = document.createElement("button");
    edit.className = "btn";
    edit.type = "button";
    edit.textContent = "Edit";
    edit.addEventListener("click", () => startEdit(i));
    const del = document.createElement("button");
    del.className = "btn";
    del.type = "button";
    del.textContent = "Delete";
    del.addEventListener("click", () => deleteApp(i));
    row.appendChild(info);
    row.appendChild(edit);
    row.appendChild(del);
    list.appendChild(row);
  });
  renderForm();
}

function cycleLabel(list, value) {
  const f = list.find((x) => x.value === value);
  return f ? f.label : value;
}

function renderForm() {
  const form = $("#app-form");
  const editing = state.editingIndex >= 0;
  form.classList.toggle("hidden", !editing);
  form.classList.toggle("form-modal", editing);
  document.body.classList.toggle("modal-open", editing);
  if (!editing) return;
  $("#form-title").textContent = state.editingIndex < state.apps.length ? "Edit app" : "Add app";
  $("#field-name").innerHTML = "";
  $("#field-name").appendChild(fieldText(state.form.name));
  $("#field-url").innerHTML = "";
  $("#field-url").appendChild(fieldText(state.form.url));
  $("#field-item").innerHTML = "";
  $("#field-item").appendChild(fieldText(state.form.item || ""));
  $("#field-type").textContent = cycleLabel(APP_TYPES, state.form.type);
  $("#field-server").textContent = cycleLabel(APP_SERVERS, state.form.server);
  $("#field-username").innerHTML = "";
  $("#field-username").appendChild(fieldText(state.form.username || ""));
  $("#field-password").innerHTML = "";
  $("#field-password").appendChild(fieldText(maskPw(state.form.password || "")));
  const wantsCreds = state.form.type === "mpv" &&
    (state.form.server === "jellyfin" || state.form.server === "emby");
  for (const el of document.querySelectorAll(".cred-only")) el.classList.toggle("hidden", !wantsCreds);
  $("#form-hint").textContent = wantsCreds
    ? "Playback mpv + server jellyfin/emby = this tile browses your server and plays natively (HEVC hwdec). URL is your server address, e.g. http://192.168.1.20:8096. User/Pass are your login for that server — enter them here, no SSH needed. Item ID is optional (a specific item to open)."
    : "Playback browser = opens the URL in a tab. Use server plex or url. Select a field and press OK to type. Switch Playback to mpv and Server to jellyfin/emby to browse a library instead.";
}

function maskPw(v) { return v ? "\u2022".repeat(v.length) : ""; }

function fieldText(value) {
  const span = document.createElement("span");
  span.textContent = value || "";
  const cur = document.createElement("span");
  cur.className = "cursor";
  span.appendChild(cur);
  return span;
}

function startEdit(i) {
  state.editingIndex = i;
  const a = state.apps[i];
  state.form = { name: a.name, url: a.url, type: a.type || "browser", server: a.server || "url", item: a.item || "", username: "", password: "" };
  renderForm();
  $("#field-name").focus();
}

function startAdd() {
  state.editingIndex = state.apps.length;
  state.form = { name: "", url: "http://", type: "browser", server: "url", item: "", username: "", password: "" };
  renderForm();
  $("#field-name").focus();
}

function cancelForm() {
  state.editingIndex = -1;
  renderForm();
  $("#btn-add").focus();
}

async function saveForm() {
  const name = state.form.name.trim();
  const url = state.form.url.trim();
  if (!name) return showToast("Name is required", true);
  if (!/^https?:\/\//i.test(url)) return showToast("URL must start with http:// or https://", true);
  const entry = { name, url, type: state.form.type, server: state.form.server };
  if (state.form.item.trim()) entry.item = state.form.item.trim();
  const apps = state.apps.slice();
  if (state.editingIndex < apps.length) apps[state.editingIndex] = entry;
  else apps.push(entry);
  try {
    await api("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ apps }),
    });
    if ((state.form.type === "mpv") &&
        (state.form.server === "jellyfin" || state.form.server === "emby") &&
        (state.form.username || state.form.password)) {
      try {
        await api("/api/players", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, username: state.form.username.trim(), password: state.form.password }),
        });
      } catch (e) {
        showToast("Saved tile, but credentials failed: " + e.message, true);
      }
    }
    showToast("Saved");
    state.editingIndex = -1;
    await loadConfig();
    setView("settings");
  } catch (err) {
    showToast(err.message, true);
  }
}

async function deleteApp(i) {
  const apps = state.apps.slice();
  apps.splice(i, 1);
  try {
    await api("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ apps }),
    });
    showToast("Deleted");
    await loadConfig();
    setView("settings");
  } catch (err) {
    showToast(err.message, true);
  }
}

/* ---------- settings: network ---------- */

async function refreshNet() {
  try {
    const data = await api("/api/network");
    state.net.interfaces = data.interfaces || [];
    if (!state.net.interfaces.length) {
      $("#net-current").textContent = "no interfaces found";
      return;
    }
    if (state.net.ifaceIdx >= state.net.interfaces.length) state.net.ifaceIdx = 0;
    const cur = state.net.interfaces[state.net.ifaceIdx];
    // Reflect the ACTUAL applied config the first time we see it, so the UI
    // doesn't always boot showing "DHCP" when the box is really on a static
    // address (which looked like the saved settings had been lost). Only do
    // this once per load so a user toggling Mode afterwards isn't overridden
    // by the 10s auto-refresh.
    if (!state.net.synced) {
      state.net.mode = (cur.method || "").indexOf("manual") >= 0 ? "static" : "dhcp";
      if (state.net.mode === "static") {
        if (!state.netForm.address) state.netForm.address = cur.address || "";
        if (!state.netForm.gateway) state.netForm.gateway = cur.gateway || "";
        if (!state.netForm.dns) state.netForm.dns = (cur.dns || []).join(",");
      }
      state.net.synced = true;
    }
    $("#net-current").textContent =
      state.net.interfaces.map((i) =>
        `${i.name} (${i.type}): ${i.state}${i.address ? " " + i.address : ""}${i.method ? " via " + i.method : ""}`
      ).join("  ·  ");
    $("#net-iface").textContent = cur.name;
    $("#net-mode").textContent = state.net.mode === "dhcp" ? "DHCP" : "Static";
    $("#net-static-fields").classList.toggle("hidden", state.net.mode !== "static");
    if (state.net.mode === "static") {
      $("#net-address").innerHTML = ""; $("#net-address").appendChild(fieldText(state.netForm.address || (cur.address || "")));
      $("#net-gateway").innerHTML = ""; $("#net-gateway").appendChild(fieldText(state.netForm.gateway || (cur.gateway || "")));
      $("#net-dns").innerHTML = ""; $("#net-dns").appendChild(fieldText(state.netForm.dns || (cur.dns || []).join(",")));
    }
  } catch (err) {
    $("#net-current").textContent = "network state unavailable: " + err.message;
  }
}

async function applyNet(btn) {
  if (!state.net.confirm) {
    state.net.confirm = true;
    btn.classList.add("danger-armed");
    btn.textContent = "Press again to APPLY (may drop this connection)";
    setTimeout(() => { state.net.confirm = false; btn.classList.remove("danger-armed"); btn.textContent = "Apply network"; }, 4000);
    return;
  }
  state.net.confirm = false;
  btn.classList.remove("danger-armed");
  btn.textContent = "Apply network";
  const cur = state.net.interfaces[state.net.ifaceIdx];
  const payload = { interface: cur.name, mode: state.net.mode, confirm: true };
  if (state.net.mode === "static") {
    payload.address = state.netForm.address.trim() || $("#net-address").textContent.trim();
    payload.gateway = state.netForm.gateway.trim() || $("#net-gateway").textContent.trim();
    payload.dns = (state.netForm.dns.trim() || $("#net-dns").textContent.trim()).split(",").map((s) => s.trim()).filter(Boolean);
  }
  try {
    await api("/api/network", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    showToast("Network applied — if you lose SSH, revert with: sudo /opt/jellyby/netapply.sh " + cur.name + " dhcp");
    await refreshNet();
  } catch (err) {
    showToast(err.message, true);
  }
}

/* ---------- on-screen keyboard ---------- */

const OSK_ROWS = [
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"],
  ["q", "w", "e", "r", "t", "y", "u", "i", "o", "p"],
  ["a", "s", "d", "f", "g", "h", "j", "k", "l", ";"],
  ["z", "x", "c", "v", "b", "n", "m", ".", "-", "/"],
  ["@", ":", "_", ",", "⌫", "␣", "OK", "CANCEL"],
];

function oskDisplay() { return state.oskTarget === "password" ? maskPw(oskValue()) : oskValue(); }

function oskValue() {
  const t = state.oskTarget;
  if (!t) return "";
  if (t.startsWith("net-")) return state.netForm[t.slice(4)] || "";
  return state.form[t] || "";
}

function oskSet(v) {
  const t = state.oskTarget;
  if (!t) return;
  if (t.startsWith("net-")) state.netForm[t.slice(4)] = v;
  else state.form[t] = v;
}

function openOsk(target) {
  state.oskTarget = target;
  state.oskOriginal = oskValue();
  $("#osk-target").textContent = (OSK_LABELS[target] || target) + ": " + oskDisplay();
  const osk = $("#osk");
  osk.innerHTML = "";
  for (const row of OSK_ROWS) {
    for (const k of row) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "osk-key" + (k === "OK" ? " ok wide" : "") + (k === "CANCEL" ? " cancel wide" : "") + (["⌫", "␣"].includes(k) ? " wide" : "");
      b.textContent = k === "␣" ? "space" : k;
      b.dataset.key = k;
      b.addEventListener("click", () => oskPress(k));
      osk.appendChild(b);
    }
  }
  $("#osk-overlay").classList.remove("hidden");
  const els = focusables();
  if (els.length) els[0].focus();
}

function closeOsk(accept) {
  if (!accept && state.oskTarget) oskSet(state.oskOriginal || "");
  state.oskTarget = null;
  $("#osk-overlay").classList.add("hidden");
  renderForm();
  refreshNet();
  if (state.editingIndex >= 0) {
    const f = $("#field-" + (state.lastTarget || "name"));
    (f || $("#btn-save")).focus();
  }
}

function oskRefreshLabel(v) {
  $("#osk-target").textContent = (OSK_LABELS[state.oskTarget] || state.oskTarget)
    + ": " + (state.oskTarget === "password" ? maskPw(v) : v);
}

// Append / edit the field text. ch "\b" = backspace, " " = space, else literal.
function oskType(ch) {
  if (!state.oskTarget) return;
  let v = oskValue();
  if (ch === "\b") v = v.slice(0, -1);
  else v += ch;
  oskSet(v);
  oskRefreshLabel(v);
}

function oskPress(k) {
  if (!state.oskTarget) return;
  if (k === "OK") return closeOsk(true);
  if (k === "CANCEL") return closeOsk(false);
  if (k === "⌫") return oskType("\b");
  if (k === "␣") return oskType(" ");
  oskType(k);
}

/* ---------- status & system ---------- */

async function refreshStatus() {
  try {
    const data = await api("/api/status");
    const box = $("#status");
    box.innerHTML = "";
    for (const [svc, st] of Object.entries(data.services)) {
      const b = document.createElement("span");
      b.className = "badge";
      const ok = st === "active";
      const name = document.createElement("b");
      name.textContent = svc;
      const val = document.createElement("span");
      val.className = ok ? "ok" : "bad";
      val.textContent = " " + st;
      b.appendChild(name);
      b.appendChild(val);
      box.appendChild(b);
    }
    // Release stamp so the device can tell you which Jellyby build it runs.
    if (data.version) {
      const ver = document.createElement("span");
      ver.className = "badge badge-version";
      ver.textContent = "Jellyby " + data.version;
      box.appendChild(ver);
    }
  } catch (err) {
    // Status badges just stay stale; log at debug level instead of silent ignore.
    console.error(`[app.js] refreshStatus failed: ${err}`);
  }
}

async function systemAction(action, btn) {
  if (state.confirmAction !== action) {
    state.confirmAction = action;
    btn.classList.add("danger-armed");
    btn.textContent = "Press again to confirm";
    setTimeout(() => {
      state.confirmAction = null;
      btn.classList.remove("danger-armed");
      btn.textContent = action === "reboot" ? "Reboot" : "Power off";
    }, 3000);
    return;
  }
  state.confirmAction = null;
  try {
    await api("/api/system/" + action, { method: "POST" });
    showToast(action === "reboot" ? "Rebooting…" : "Powering off…");
  } catch (err) {
    showToast(err.message, true);
  }
}

/* ---------- init ---------- */

async function loadConfig() {
  const data = await api("/api/config");
  state.apps = data.apps || [];
  try {
    const pl = await api("/api/players");
    state.players = pl.players || {};
  } catch (e) {
    state.players = {};
  }
  renderHome();
  renderSettings();
}

/* A tile still pointing at a shipped *.local example URL has never been edited. */
function isExample(app) { return /\.local(:|\/|$)/i.test(app.url || ""); }
function wantsCreds(app) {
  return app.type === "mpv" && (app.server === "jellyfin" || app.server === "emby");
}

$("#btn-add").addEventListener("click", startAdd);
$("#btn-save").addEventListener("click", saveForm);
$("#btn-cancel").addEventListener("click", cancelForm);
$("#field-name").addEventListener("click", () => { state.lastTarget = "name"; openOsk("name"); });
$("#field-url").addEventListener("click", () => { state.lastTarget = "url"; openOsk("url"); });
$("#field-item").addEventListener("click", () => { state.lastTarget = "item"; openOsk("item"); });
$("#field-username").addEventListener("click", () => { state.lastTarget = "username"; openOsk("username"); });
$("#field-password").addEventListener("click", () => { state.lastTarget = "password"; openOsk("password"); });
$("#field-type").addEventListener("click", (e) => {
  const dir = Number(e.target.dataset.dir || 1);
  state.form.type = cycleValue(APP_TYPES, state.form.type, dir);
  renderForm();
});
$("#field-server").addEventListener("click", (e) => {
  const dir = Number(e.target.dataset.dir || 1);
  state.form.server = cycleValue(APP_SERVERS, state.form.server, dir);
  renderForm();
});
$("#net-iface").addEventListener("click", (e) => {
  const dir = Number(e.target.dataset.dir || 1);
  state.net.ifaceIdx = (state.net.ifaceIdx + dir + state.net.interfaces.length) % Math.max(1, state.net.interfaces.length);
  refreshNet();
});
$("#net-mode").addEventListener("click", (e) => {
  const dir = Number(e.target.dataset.dir || 1);
  state.net.mode = cycleValue([{ value: "dhcp" }, { value: "static" }], state.net.mode, dir);
  refreshNet();
});
$("#net-address").addEventListener("click", () => { state.lastTarget = "net-address"; openOsk("net-address"); });
$("#net-gateway").addEventListener("click", () => { state.lastTarget = "net-gateway"; openOsk("net-gateway"); });
$("#net-dns").addEventListener("click", () => { state.lastTarget = "net-dns"; openOsk("net-dns"); });
$("#btn-net-apply").addEventListener("click", (e) => applyNet(e.target));
$("#btn-reboot").addEventListener("click", (e) => systemAction("reboot", e.target));
$("#btn-poweroff").addEventListener("click", (e) => systemAction("poweroff", e.target));
$("#btn-home").addEventListener("click", () => setView("home"));
$("#btn-play-home").addEventListener("click", () => hidePlayOverlay());

setInterval(() => {
  if (state.view === "settings" && !state.oskTarget) refreshStatus();
}, 10000);

loadConfig().then(() => setView("home")).catch((err) => showToast(err.message, true));
