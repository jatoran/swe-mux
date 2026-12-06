"""Where the web app's own document lives on the daemon's origin.

The app is served at `/app/`, not at `/`, and the installed app's manifest claims
exactly that prefix (`frontend/public/manifest.webmanifest`: `scope` and
`start_url`). The prefix is what lets a Preview open as a real browser tab.

On Android an installed PWA is a WebAPK: an app whose link filter covers every URL
under the manifest's `scope` on the app's host, with no port in the filter. With
`scope: "/"` that included `/preview/<id>/...`, so the pane's External button
(`window.open`) was captured back into a second, chrome-less copy of swe-mux rather
than opening in the browser. A second port would not have helped, since the filter
ignores ports; only a URL outside the scope's path prefix leaves the app. `/` itself
still answers, with a redirect here, so every bookmark, QR code and typed address
keeps working.

Stdlib only: the desktop shell imports this before any daemon runtime exists.
"""

from __future__ import annotations

from urllib.parse import urlencode

#: The path the app's document is served at, and the installed app's `scope`.
APP_PATH = "/app/"


def app_url(origin: str, query: dict[str, str] | None = None) -> str:
    """The app's page on ``origin``, optionally carrying ``query``."""
    url = f"{origin.rstrip('/')}{APP_PATH}"
    return f"{url}?{urlencode(query)}" if query else url
