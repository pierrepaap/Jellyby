/* Jellyby: remove YouTube Shorts.
 *
 * Two jobs CSS can't do on its own:
 *   1. Redirect any /shorts/<id> navigation to the normal /watch?v=<id> page,
 *      so a Short that is opened directly plays in the full player (with the
 *      remote's normal controls) instead of the vertical Shorts viewer.
 *   2. Prune Shorts nodes that only become identifiable after render (e.g. a
 *      shelf whose title text is "Shorts", which has no stable attribute),
 *      and keep pruning as YouTube's SPA swaps content in without a reload.
 *
 * Defensive by design: every step is wrapped so a YouTube DOM change can only
 * break the one thing it touches, never the page.
 */
"use strict";

(function () {
  /* ---- 1. /shorts/<id> -> /watch?v=<id> ------------------------------- */
  function unshortUrl(href) {
    try {
      const u = new URL(href, location.origin);
      const m = u.pathname.match(/^\/shorts\/([A-Za-z0-9_-]{6,})/);
      if (m) return u.origin + "/watch?v=" + m[1] + u.search.replace(/^\?/, u.search ? "&" : "");
    } catch (e) {}
    return null;
  }

  function redirectIfShorts() {
    const to = unshortUrl(location.href);
    if (to && to !== location.href) location.replace(to);
  }
  redirectIfShorts();

  // YouTube is a single-page app: catch client-side navigations too.
  for (const evt of ["yt-navigate-finish", "yt-page-data-updated", "popstate"]) {
    window.addEventListener(evt, redirectIfShorts, true);
  }
  // Intercept clicks on /shorts links and send them to the watch page instead.
  document.addEventListener(
    "click",
    function (e) {
      const a = e.target && e.target.closest ? e.target.closest('a[href*="/shorts/"]') : null;
      if (!a) return;
      const to = unshortUrl(a.getAttribute("href") || a.href);
      if (to) {
        e.preventDefault();
        e.stopPropagation();
        location.assign(to);
      }
    },
    true
  );

  /* ---- 2. Prune Shorts shelves identified only by their title text ---- */
  const SHELF_TAGS = [
    "ytd-rich-shelf-renderer",
    "ytd-reel-shelf-renderer",
    "ytd-rich-section-renderer",
  ];

  function pruneByTitle(root) {
    try {
      for (const tag of SHELF_TAGS) {
        for (const el of (root.querySelectorAll ? root.querySelectorAll(tag) : [])) {
          const t = (el.querySelector("#title, #title-text, .title") || {}).textContent || "";
          if (/^\s*shorts\s*$/i.test(t)) el.style.display = "none";
        }
      }
    } catch (e) {}
  }

  function run() {
    pruneByTitle(document);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", run, { once: true });
  } else {
    run();
  }

  // Keep pruning as the SPA streams in new content.
  try {
    const mo = new MutationObserver(function (muts) {
      for (const m of muts) {
        for (const n of m.addedNodes) {
          if (n.nodeType === 1) pruneByTitle(n);
        }
      }
    });
    mo.observe(document.documentElement, { childList: true, subtree: true });
  } catch (e) {}
})();
