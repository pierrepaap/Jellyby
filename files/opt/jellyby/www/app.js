"use strict";

const state = {
  apps: [],
  view: "home",
  editingIndex: -1,
  form: { name: "", url: "", type: "browser", server: "url", item: "", username: "", password: "" },
  players: {},
  oskTarget: null,
  confirmAction: null,
  net: { interfaces: [], ifaceIdx: 0, mode: "dhcp", confirm: false, synced: false },
  netForm: { address: "", gateway: "", dns: "" },
  media: { app: null, stack: [], items: [], sections: null, prevFocus: null },
  // Last focused element per nav scope (media tiles remember item id + index
  // in the view's focusable list), so re-renders / view switches restore focus
  // instead of snapping back to the first tile.
  focusMem: {},
  // Long-press OK tracking: keydown arms a hold timer on a media tile,
  // keyup decides short vs long. Null when no press is in flight.
  pressHold: null,
};

const $ = (sel) => document.querySelector(sel);

// Hold time after which an OK (Enter) press counts as a long press. Same value
// as CEC_LONGPRESS_MS in cec_kbd.c so the remote's Home long-press and the
// UI's OK long-press feel identical.
const LONGPRESS_MS = 800;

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

/* Remember the currently focused element as {id, index} within the active nav
   scope (id = data-item-id on media tiles). Returns null when focus is not
   inside the current scope. Used to restore focus after a re-render. */
function rememberFocus() {
  const cur = document.activeElement;
  if (!cur) return null;
  const els = focusables();
  const idx = els.indexOf(cur);
  if (idx < 0) return null;
  return { id: (cur.dataset && cur.dataset.itemId) || null, index: idx };
}

/* Focus an element AND scroll it fully into view. On the TV/kiosk the settings
   screen scrolls, so d-pad navigation to controls lower down (Apply network,
   Reboot, Power off, Back) looked "unreachable" because focus moved off-screen
   without the viewport following. Centring the focused control keeps every
   control — especially Apply — visible and reachable with the d-pad.
   NOTE: this helper is called from restoreFocus/gridMove/moveFocus — the nav
   refactor must keep this definition in sync with all call sites. */
function focusEl(el) {
  if (!el) return;
  el.focus({ preventScroll: true });
  try {
    el.scrollIntoView({ block: "center", inline: "nearest", behavior: "smooth" });
  } catch (_) {
    el.scrollIntoView(false);
  }
}

/* Focus the first focusable unless prev (a rememberFocus() snapshot) points at
   a surviving element: prefer the same item id, else the nearest index. */
function restoreFocus(prev) {
  const els = focusables();
  if (!els.length) return;
  let target = null;
  if (prev) {
    if (prev.id) {
      target = els.find((el) => el.dataset && el.dataset.itemId === prev.id) || null;
    }
    if (!target && typeof prev.index === "number") {
      target = els[Math.min(prev.index, els.length - 1)] || null;
    }
  }
  focusEl(target || els[0]);
}

/* True when the active nav scope is the wrapping media grid (deeper library /
   series levels) rather than the horizontal sectioned rows. Grid navigation
   gets column tracking + row-edge wrap-around; rows keep geometric nav. */
function inMediaGrid() {
  if (state.oskTarget || state.playOverlay || state.view !== "media") return false;
  const g = $("#media-grid");
  return !!g && g.classList.contains("media-grid") && !g.classList.contains("media-sectioned");
}

/* Group the focusable elements of a wrapping grid into visual rows, ordered
   top-to-bottom and left-to-right within each row. */
function gridRows(els) {
  const sorted = [...els].sort((a, b) => {
    const ra = a.getBoundingClientRect();
    const rb = b.getBoundingClientRect();
    return (ra.top - rb.top) || (ra.left - rb.left);
  });
  const rows = [];
  for (const el of sorted) {
    const r = el.getBoundingClientRect();
    const last = rows[rows.length - 1];
    if (last && Math.abs(last.top - r.top) < Math.max(24, last.h / 2)) {
      last.els.push(el);
      last.top = (last.top + r.top) / 2;
      last.h = Math.max(last.h, r.height);
    } else {
      rows.push({ top: r.top, h: r.height, els: [el] });
    }
  }
  return rows;
}

/* Grid-mode directional move. Returns true when focus moved.
   - Vertical: stay in the same column — pick the target-row element whose
     centre-x is nearest the current tile's centre-x.
   - Horizontal: step within the row; at a row edge wrap to the previous
     row's last tile (left) / next row's first tile (right), same grid only. */
function gridMove(cur, els, cx, dx, dy) {
  const rows = gridRows(els);
  const ri = rows.findIndex((r) => r.els.includes(cur));
  if (ri < 0) return false;
  const row = rows[ri];
  const ci = row.els.indexOf(cur);
  if (dy !== 0) {
    const trow = rows[ri + dy];
    if (!trow || !trow.els.length) return false; // grid edge: fall back to generic
    let best = null;
    let bd = Infinity;
    for (const el of trow.els) {
      const r = el.getBoundingClientRect();
      const d = Math.abs(r.left + r.width / 2 - cx);
      if (d < bd) { bd = d; best = el; }
    }
    if (best) { focusEl(best); return true; }
    return false;
  }
  if (dx > 0 && ci < row.els.length - 1) { focusEl(row.els[ci + 1]); return true; }
  if (dx < 0 && ci > 0) { focusEl(row.els[ci - 1]); return true; }
  // Row edge: wrap within the same grid (right end -> next row start,
  // left start -> previous row end).
  const nrow = rows[ri + dx];
  if (nrow && nrow.els.length) {
    focusEl(dx > 0 ? nrow.els[0] : nrow.els[nrow.els.length - 1]);
    return true;
  }
  return false;
}

function moveFocus(dx, dy) {
  const els = focusables();
  if (!els.length) return;
  const cur = document.activeElement;
  const inList = cur && els.includes(cur);
  if (!inList) { focusEl(els[0]); return; }
  const cr = cur.getBoundingClientRect();
  const cx = cr.left + cr.width / 2;
  const cy = cr.top + cr.height / 2;
  if (inMediaGrid() && gridMove(cur, els, cx, dx, dy)) return;
  // Generic geometric nearest-neighbour (sectioned rows, home, settings).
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
      // settings fields, so a USB keyboard was useless there. (Media tiles are
      // the exception: their click is deferred to keyup so a long hold can
      // toggle watched instead of also starting playback — see below.)
      if (cur && (cur.tagName === "BUTTON" || cur.tagName === "A")) {
        e.preventDefault();
        // On a media tile the click is DEFERRED to keyup: browsers fire
        // Enter's click on keydown, so clicking here would start playback
        // immediately and a long hold would BOTH play and toggle. Instead
        // keydown only arms the hold timer; keyup decides: released before
        // LONGPRESS_MS -> short press (click = play/open), held past it ->
        // the timer fired toggleWatched() and the keyup swallows the click.
        // Autorepeat keydowns (e.repeat) and a second arming while a press is
        // in flight must not re-arm: only the FIRST keydown arms the timer.
        if (cur.classList && cur.classList.contains("media-tile")) {
          if (!e.repeat && !state.pressHold) {
            state.pressHold = {
              el: cur,
              fired: false,
              timer: setTimeout(() => {
                if (state.pressHold) state.pressHold.fired = true;
                toggleWatched(cur);
              }, LONGPRESS_MS),
            };
          }
        } else {
          cur.click();
        }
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

/* Resolve a pending OK press on a media tile at keyup: if the hold timer
   already fired (>= LONGPRESS_MS) this was a long press — toggleWatched()
   already ran and the click is suppressed; otherwise it was a short press
   and the deferred click now activates the tile (play / open), exactly like
   the old keydown-click behaviour. Focus having moved elsewhere in between
   cancels the click. */
document.addEventListener("keyup", (e) => {
  if (e.key !== "Enter" || !state.pressHold) return;
  const ph = state.pressHold;
  clearTimeout(ph.timer);
  state.pressHold = null;
  if (ph.fired) { e.preventDefault(); return; } // long press: no click
  if (ph.el && document.activeElement === ph.el) ph.el.click(); // short press
});

/* ---------- views ---------- */

function setView(view) {
  // Capture focus before the DOM swap so the new view can restore it.
  const prev = rememberFocus();
  if (prev) state.focusMem[state.view] = prev;
  state.view = view;
  $("#view-home").classList.toggle("hidden", view !== "home");
  $("#view-settings").classList.toggle("hidden", view !== "settings");
  $("#view-media").classList.toggle("hidden", view !== "media");
  $("#view-label").textContent = view;
  if (view === "settings") { state.net.synced = false; refreshStatus(); refreshNet(); }
  restoreFocus(state.focusMem[view] || null);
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
      const a = document.createElement("a");
      a.className = "tile";
      a.href = app.url;
      a.target = "_blank";
      a.rel = "noopener";
      const span = document.createElement("span");
      span.textContent = app.name;
      a.appendChild(span);
      grid.appendChild(a);
    }
  }
  grid.appendChild($("#remote-help").content.cloneNode(true));
  const gear = document.createElement("button");
  gear.className = "tile tile-settings";
  gear.type = "button";
  gear.textContent = "⚙ Settings";
  gear.addEventListener("click", () => setView("settings"));
  grid.appendChild(gear);
}

function openMedia(app) {
  if (app.type !== "mpv") {
    window.open(app.url, "_blank", "noopener");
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
  // Keep the focus snapshot across the async refresh so renderMedia() can
  // restore it on the freshly rendered tiles.
  state.media.prevFocus = rememberFocus() || state.media.prevFocus;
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

/* Caption line 2: "YEAR · ★RATING" — each part only when present, the "·"
   separator only when both are present; empty string when neither. */
function metaLine(it) {
  const parts = [];
  if (it.year) parts.push(String(it.year));
  if (it.rating != null) parts.push("★" + it.rating);
  return parts.join(" · ");
}

function mediaTile(it) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "media-tile" + (it.resumed ? " resumed" : "") + (it.played ? " watched" : "");
  b.dataset.itemId = it.id;
  // Layout A: poster on top, solid caption strip BELOW the poster (never
  // overlaid on the artwork) so the title is always fully legible.
  const pwrap = document.createElement("div");
  pwrap.className = "media-poster-wrap";
  if (it.poster) {
    const img = document.createElement("img");
    img.className = "media-poster";
    img.loading = "lazy";
    img.alt = "";
    img.src = "/api/media/poster?" + mediaQ() + "&item=" + encodeURIComponent(it.id);
    img.addEventListener("error", () => img.remove());
    pwrap.appendChild(img);
  }
  // Progress bar pinned to the bottom edge of the poster.
  if (!it.isFolder && it.progress != null && it.progress > 0) {
    const p = document.createElement("div");
    p.className = "media-progress";
    const fill = document.createElement("div");
    fill.className = "media-progress-fill";
    fill.style.width = Math.max(0, Math.min(100, it.progress)) + "%";
    p.appendChild(fill);
    pwrap.appendChild(p);
  }
  b.appendChild(pwrap);
  if (!it.isFolder && it.resume > 0) {
    const r = document.createElement("em");
    r.className = "media-resume";
    r.textContent = fmtTicks(it.resume);
    b.appendChild(r);
  }
  // Watched badge: checkmark chip on the poster's top-left corner (the
  // resume chip owns the top-right). CSS dims the whole tile.
  if (!it.isFolder && it.played) {
    const w = document.createElement("em");
    w.className = "media-watched";
    w.textContent = "✓";
    b.appendChild(w);
  }
  const cap = document.createElement("div");
  cap.className = "media-caption";
  const label = document.createElement("span");
  label.className = "media-label";
  label.textContent = (it.resumed ? "▶ " : "") + it.name +
    (it.series ? " · " + it.series : "");
  cap.appendChild(label);
  const meta = metaLine(it);
  if (meta) {
    const m = document.createElement("span");
    m.className = "media-meta";
    m.textContent = meta;
    cap.appendChild(m);
  }
  b.appendChild(cap);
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
  const prev = rememberFocus();
  if (prev) state.media.prevFocus = prev;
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
    restoreFocus(state.media.prevFocus);
    return;
  }
  // Deeper levels (inside a library / series): the classic wrapping grid.
  grid.classList.add("media-grid");
  grid.classList.remove("media-sectioned");
  if (!state.media.items.length) { mediaEmpty(grid); return; }
  for (const it of state.media.items) grid.appendChild(mediaTile(it));
  restoreFocus(state.media.prevFocus);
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
      showToast("MPV failed (" + (res.reason || "resolve") + ") — opening browser", true);
      window.open(res.url || state.media.app.url, "_blank", "noopener");
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

/* Long-press OK on a media tile: toggle the item's Played flag on the
   jellyfin/emby server. On success the tile is updated in place (watched
   -> checkmark + dimmed, and removed from any Continue-Watching section
   because "seen" means no resume); on failure only an error toast shows
   and the tile is left unchanged — the launcher never crashes. */
async function toggleWatched(tile) {
  const itemId = tile.dataset.itemId;
  if (!itemId || !state.media.app) return;
  const it = findMediaItem(itemId);
  if (!it || it.isFolder) return;
  const played = !it.played;
  try {
    await api("/api/media/played", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ app: state.media.app.name, item: itemId, played }),
    });
  } catch (err) {
    showToast("Could not update watched: " + err.message, true);
    return;
  }
  applyPlayedToState(itemId, played);
  showToast(played ? "✓ Marked watched" : "Marked unwatched");
  renderMedia();
}

function findMediaItem(itemId) {
  if (state.media.sections) {
    for (const sec of state.media.sections)
      for (const it of sec.items) if (it.id === itemId) return it;
    return null;
  }
  return state.media.items.find((it) => it.id === itemId) || null;
}

/* Reflect a server-side Played flip in the local model, then let the caller
   re-render. Marking played clears resume (the server does too) and drops
   the item from any Continue Watching section; un-marking restores the
   plain tile (it reappears in Continue Watching on the next reload). */
function applyPlayedToState(itemId, played) {
  // The same item can appear in more than one section (each section is its
  // own list of objects), so update EVERY instance, not just the first found.
  const all = state.media.sections
    ? state.media.sections.flatMap((s) => s.items)
    : state.media.items;
  for (const it of all) {
    if (it.id !== itemId) continue;
    it.played = played;
    if (played) { it.resumed = false; it.resume = 0; }
  }
  if (played && state.media.sections) {
    for (const sec of state.media.sections) {
      if (/continue watching/i.test(sec.title)) sec.items = sec.items.filter((x) => x.id !== itemId);
    }
    state.media.sections = state.media.sections.filter((s) => s.items.length);
  }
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
    /* ignore */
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

setInterval(() => {
  if (state.view === "settings" && !state.oskTarget) refreshStatus();
}, 10000);

loadConfig().then(() => setView("home")).catch((err) => showToast(err.message, true));
