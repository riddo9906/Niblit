# Browser Workspace extensions (R21 follow-up, 2026-12-20)

Status: implemented and tested in `Niblit` and `niblit-ui`. Live Tauri UI run on
Riyaad's PC is still pending (see "What is not verified").

## What was added

1. **Browser settings owned by Core** (`modules/browser/settings.py`, `GET/PUT /browser/settings`)
   - homepage, search engine URL, default zoom, ad-block toggle + per-site allow
     list, downloads toggle (default refuse), GPU mode (`default`, `low_power`,
     `disabled`), saved-passwords toggle, Do Not Track hint, clear-on-exit hint.
   - Stored as JSON under `<NIBLIT_DATA_DIR>/browser/settings.json`. The Tauri
     host applies them through `browser_configure`; GPU mode applies to new views
     or after reopening the app.
2. **Browser history owned by Core** (`modules/browser/history.py`, `/browser/history`)
   - SQLite at `<NIBLIT_DATA_DIR>/browser/history.sqlite3`; http(s) only,
     consecutive duplicate URLs collapse, bounded to 5000 rows. Search, delete
     one entry, clear all. The UI records visits on inspection/page load.
3. **Password vault** (`modules/browser/vault.py`, `/browser/vault...`)
   - Password ciphertext is encrypted with Windows DPAPI (CurrentUser) before
     storage in `<NIBLIT_DATA_DIR>/browser/vault.sqlite3`; plaintext is never
     written, logged or returned by listing.
   - Save and fill are explicit user actions. Fill issues a one-time, short-lived
     (120 s) ticket bound to the site origin; Core consumes it once and the Tauri
     host fills the page only when the current view origin matches.
   - Non-Windows platforms report the OS store as unavailable; no plaintext fallback.
4. **Real ad blocking** (`niblit-ui/src-tauri/src/browser.rs`, `adblock-list.txt`)
   - EasyList-style bundled list (domain + URL pattern rules) with a pure Rust
     matcher (unit-tested). In WebView2 the block is a `WebResourceRequested`
     filter that returns a synthetic HTTP 403 response at the network layer, not
     CSS hiding. Toggle, per-site allow list, session blocked counter and
     `browser://adblock` events.
5. **Accounts and sessions**
   - WebView2 profile sits in `app_data_dir()/browser/profiles/<profile>` via
     `WebviewBuilder::data_directory`, so cookies and site sessions persist.
     The path is shown in the Accounts/Settings panel and reported by
     `browser_profile_info`. Clear profile data closes browser views and removes
     the profile folder. Normal embedded login is supported; popup OAuth opens as
     a tab and may not finish — stated in the UI.
6. **Live Niblit panel and embedded chat**
   - The panel shows the active tab title, URL, state, text excerpt, links and
     interactive elements from Core-recorded inspection (labeled untrusted).
   - Chat posts to Core `/chat/stream` (`workspace_id: browser`) and shows the
     model name and tool trace. No second chat backend.
7. **Model control through the one governed executor**
   - `modules/browser/tools.py` registers `browser_read_page` (read-only) and
     `browser_navigate`, `browser_click`, `browser_type`, `browser_scroll`
     (mutations) on the existing `LlmToolLoop` in `build_governed_tool_loop`.
   - Mutations issue a one-time approval through `modules.approval_authority`
     (same authority as other approval-gated tools). Approval is bound to
     principal, tool, workspace root `browser-workspace`, session, tab, action
     and arguments. Consumption is single-use; replay is refused and audited.
   - After approval Core records a pending action in
     `<NIBLIT_DATA_DIR>/browser/actions.sqlite3`; the renderer runs that bounded
     action in the active view through `browser_execute_action`, then reports the
     observation back to Core (`/browser/actions/{id}/result`). Rust validates
     URL scheme/action shape and fails on a stale page URL; it never authorizes.
   - Browser tools are excluded from the generic PDP skip list explicitly via
     `BROWSER_HANDLER_APPROVAL_TOOLS` because the handler consumes the Core
     approval itself, matching the MCP desktop tools pattern.
8. **Flash via bundled Ruffle** (`public/ruffle/`, `browser_open_ruffle`)
   - Inspection detects SWF links, `<object>/<embed>` Flash MIME and SWF page
     URLs. The panel offers "Play in Ruffle", which opens a local child view
     with Ruffle 0.8.0 (WASM) vendored in the app assets (MIT/Apache-2.0
     licenses included). Ruffle runs offline.
   - Honest limits shown in the UI: standalone SWF and many AS2/AS3 games work;
     online games that need a remote game server (Wartune login etc.) may not
     work because Ruffle does not fully emulate server networking; DRM content
     does not work.

## Shared contract

`contracts/niblit.browser-workspace-1.schema.json` is extended additively with
`historyEntry`, `browserSettings`, `vaultEntry`, `browserAction`, inspection
`interactive`/`flash`, and the new event types. Tests validate real records
against it.

## Security posture

- Only http(s) URLs are accepted by browser commands, navigation handler and
  action execution.
- Page text, links, interactive elements and chat tool observations are
  untrusted data, labeled so in the read tool and the panel.
- Passwords are handled only in the explicit save/fill flow; the Rust fill
  command emits `{ok, observation}` and never echoes the password.
- No new authority store; approvals and audit reuse existing Core authority.
- Data locations are relative to `NIBLIT_DATA_DIR` or the runtime app data
  directory; no fixed machine paths were added.

## Tests

- `tests/test_browser_extensions.py`: settings persistence/validation, history
  persistence/search/clear, vault OS-store encryption (fake protector) with no
  plaintext on disk, origin-bound single-use fill tickets, governed browser
  action approval/single-use/replay refusal/audit, untrusted read labeling,
  registration on the loop, schema validation.
- `tests/test_browser_r21.py`: existing browser workspace tests (one pre-existing
  embedding test fails on the baseline without Cloud; see report).
- `niblit-ui/src-tauri`: `cargo test --lib browser` — 7 tests (URL rules, labels,
  blocklist matching, adblock toggle/allow list, action script escaping, origin
  normalization).
- `niblit-ui/src/__tests__/browser-extensions.test.ts` plus existing
  `workspace-browser.test.ts` via Vitest; TypeScript build (`npm run build`).

## What is not verified

- The Tauri app was not launched against the live Core in this pass, so the
  live UI flows (login, Ruffle playback of a real SWF, WebView2 network block
  count, chat streaming) have not been observed end to end.
- Ruffle playback of remote SWF URLs depends on the remote server/CORS; offline
  SWF files not hosted with permissive CORS may fail to load in the local view.
