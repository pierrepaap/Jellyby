// Jellyby Universal Home Escape
//
// The Jellyby kiosk is ONE shared --kiosk Chromium. Browser tiles now navigate
// the SAME tab (see www/app.js), so there is exactly one tab. app.js installs a
// keydown handler for the Jellyby home/tiles UI, but that handler only runs on
// the home document (127.0.0.1:8901). On any OTHER site (YouTube, a deep page,
// a hung page) app.js is absent and the CEC remote cannot get back to home.
//
// This content script runs on EVERY page except the home launcher itself. It
// listens for the dedicated "HOME" remote key and force-navigates the tab back
// to the Jellyby home launcher. Result: the user is NEVER stuck.
//
// Remote key: the red colour button. cec-kbd maps CEC f2_red (0x72) -> evdev
// KEY_F2, which Chromium delivers to pages as a "F2" keydown. F2 is otherwise
// unused by both the Jellyby UI and YouTube leanback navigation (which uses the
// d-pad + Enter + Back), so it is a safe universal escape.
//
// We listen in the CAPTURE phase at window level so we fire before any page
// handler can swallow the key, and we hard-assign location so history state,
// SPA routers and hung JS cannot block the navigation.

(function () {
  "use strict";
  var HOME = "http://127.0.0.1:8901/";

  function isHomeKey(e) {
    // Primary (Epson projector & any CEC remote with a HOME button): the
    // remote HOME key. cec-kbd maps the CEC menu/home codes (root_menu 0x09,
    // contents/top/dvd menu) -> evdev KEY_HOME, which Chromium delivers as a
    // "Home" keydown. The Epson remote has NO colour buttons, so HOME is the
    // reliable universal-escape key for it.
    if (e.key === "Home") return true;
    // Legacy / colour-button remotes: F2 (red) still works everywhere.
    if (e.key === "F2") return true;
    return false;
  }

  function onKey(e) {
    if (!isHomeKey(e)) return;
    try {
      e.preventDefault();
      e.stopImmediatePropagation();
    } catch (_) {}
    // Hard navigation of the single kiosk tab back to the Jellyby launcher.
    try {
      window.top.location.href = HOME;
    } catch (_) {
      // Cross-origin top frame: navigate our own frame; the top will follow on
      // the main_frame rule, but as a fallback also try location.assign.
      try { location.href = HOME; } catch (__) {}
    }
  }

  window.addEventListener("keydown", onKey, true);
  document.addEventListener("keydown", onKey, true);
})();
