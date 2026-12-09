# YouTube TV User-Agent extension (`tv-ua`)

## Why this exists

The Jellyby kiosk is a **single, long-lived Chromium** launched by
`/opt/jellyby/kiosk.sh` in `--kiosk` mode against the local launcher
(`http://127.0.0.1:8901/`). A "browser" tile does **not** spawn its own
Chromium — the launcher calls `window.open(app.url, "_blank")`, opening a new
**tab in that same Chromium instance** (see `www/app.js`).

The desktop `www.youtube.com` site needs a mouse and is not d-pad/arrow-key
navigable. YouTube's remote-navigable TV UI (the "leanback" / TVHTML5 SPA)
lives at `https://www.youtube.com/tv`, but that path is **User-Agent gated**:

* With Chromium's normal desktop UA, `/tv` returns a ~6 KB stub
  (`<title>YouTube TV</title>`) telling you to use a TV — not the app.
* With a smart-TV / console UA, `/tv` returns the full ~240 KB leanback SPA
  (`<title>YouTube on TV</title>`, `ytlr`/`tvhtml5` markers) that responds to
  ArrowUp/Down/Left/Right + Enter.

## Why a scoped extension and not `--user-agent`

Because all browser tiles share one Chromium, a global
`chromium --user-agent="<TV UA>"` flag would also change the UA seen by the
Jellyfin / Emby web UIs and the local Jellyby launcher UI — a regression.

This MV3 extension uses `declarativeNetRequest` to **set the User-Agent request
header only for `youtube.com` and `googlevideo.com`** (`requestDomains` in
`rules.json`). Jellyfin/Emby (`media.home`) and the local UI (`127.0.0.1:8901`)
are different hosts, so their UA is untouched. The change is reversible by
removing this extension directory and restoring the old tile URL.

## The UA

PlayStation 4 console UA — a long-lived, actively-supported large-screen client
that YouTube serves the leanback app to:

```
Mozilla/5.0 (PlayStation; PlayStation 4/12.00) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Safari/605.1.15
```

Empirically on this board (Chromium 156) a Tizen smart-TV UA and a Cobalt UA
also worked; the PS4 UA was chosen as primary.

## Shorts note

The existing `no-shorts` extension targets the desktop/mobile YouTube DOM. The
leanback (`/tv`) app structures Shorts differently, so those CSS/JS selectors do
not necessarily apply to the TV UI. This is left as-is — a cosmetic follow-up,
not a blocker for TV navigation.
