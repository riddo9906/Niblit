"""Core-owned Browser Workspace coordination (R21).

Boundary that matters: Core does **not** render web pages and does not accept
page DOM as evidence. The Desktop owns the renderer (an embedded WebView2 child
webview in the packaged application); Core owns the authoritative session/tab
metadata, the audit event stream, and the two privileged operations a browser
session may request:

* *research this page* — Core re-acquires the URL through the Internet Manager's
  own acquisition path (SSRF policy, robots, extraction, citation validation),
  so what is cited is fetched by Core, not copied from the page;
* *save selection to memory* — a two-step proposal/admission, so a user-selected
  quotation is stored as a `user_supplied` observation with its quote hash, never
  promoted to a source-supported claim by the browser alone.

Tab state transitions and event names are restricted to a fixed vocabulary so a
page (or a compromised renderer) cannot invent a privileged event.
"""

from modules.browser.session import (
    BROWSER_CONTRACT,
    BrowserError,
    BrowserSessionManager,
    EVENT_TYPES,
    TAB_STATES,
    get_browser_manager,
)

__all__ = [
    "BROWSER_CONTRACT",
    "BrowserError",
    "BrowserSessionManager",
    "EVENT_TYPES",
    "TAB_STATES",
    "get_browser_manager",
]
