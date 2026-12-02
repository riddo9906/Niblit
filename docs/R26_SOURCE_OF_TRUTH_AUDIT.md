# R26 Source-of-Truth Audit (Gate 0)

Date: 2026-11-29. Read-only audit. No source repository other than
`D:/NiblitAIOS/repositories/Niblit` was modified.

## Method

For every known copy: resolve the Git root, branch, HEAD, upstream and
divergence; count tracked files; separate staged / unstaged / untracked
entries; compare corresponding sources; identify files that exist in only one
copy; decide ownership from evidence (content + behaviour), never from
directory name or commit date alone.

## Repository matrix (measured)

| Path | Branch | HEAD | Upstream | Ahead/Behind | Tracked | Dirty | Unstaged | Untracked |
|---|---|---|---|---|---|---|---|---|
| `D:/NiblitAIOS/repositories/Niblit` | fix/exness-demo-readiness-20261118 | 9057d05 | origin/same | 0/0 | 1863 | 106 | 26 | 98 |
| `C:/Users/Riyaad/Documents/GitHub/Niblit` | fix/exness-demo-readiness-20261118 | 9057d05a | origin/same | 0/0 | 1863 | 85 | 34 | 85 |
| `D:/NiblitAIOS/repositories/niblit-cloud-server` | main | 5a3f203 | origin/main | 0/0 | 159 | 25 | 11 | 18 |
| `C:/Users/Riyaad/Documents/GitHub/Niblit-cloud-server` | main | 5a3f203 | origin/main | 0/0 | 159 | 51 | 14 | 119 |
| `D:/NiblitAIOS/repositories/niblit-ui` | main | 473b382 | origin/main | 0/0 | 156 | 8 | 4 | 3 |
| `C:/Users/Riyaad/Documents/GitHub/niblit-ui` | main | 473b382 | origin/main | 0/0 | 156 | 44 | 14 | 31 |
| `C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos` | master | cc56727 | origin/master | 0/0 | 206 | 17 | 3 | 25 |
| `C:/Users/Riyaad/Documents/GitHub/freqtrade` | develop | fe735187a | origin/develop | 0/0 | 776 | 0 | 0 | 0 |

Both Niblit copies share the same HEAD but hold **different uncommitted work**
(106 vs 85 dirty entries), so HEAD equality proves nothing about content.

## Ownership decisions (evidence-based)

### Core — `D:/NiblitAIOS/repositories/Niblit`

Owner of `server.py`, `modules/*`, `services/mt5_adapter`, `tests/`, runtime
descriptors and the engineering doctrine. Chosen because it is the tree the
live Core process actually runs from (uvicorn `server:app`, cwd
`D:/NiblitAIOS/repositories/Niblit`, PID 8996/21180) and because it holds the
newest `server.py` and the only copy of `modules/venue_desk.py` and
`services/mt5_adapter/app.py`.

`config/runtime.r23.json` is the authoritative runtime descriptor: it names the
Cloud entrypoint, the MT5 adapter interpreter
(`D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe`), Core's module
(`server:app`) and every port. Live processes were verified against it.

### UI — `C:/Users/Riyaad/Documents/GitHub/niblit-ui`

Source of record. Evidence:

- `src/` holds **103** files against **75** in the D-drive copy.
- 31 untracked files exist only here: the R22 workspace surface
  (`src/pages/LauncherPage.tsx`, `MarketDeskPage.tsx`, `BrowserPage.tsx`,
  `CapabilitiesPage.tsx`, `ControlPlanePage.tsx`, `DesktopCommanderPage.tsx`,
  `IntelPage.tsx`, `SearchPage.tsx`, `ActivityPage.tsx`,
  `DomainWorkspacePage.tsx`) plus their services (`controlPlaneApi.ts`,
  `marketApi.ts`, `browserApi.ts`, `desktopCommanderApi.ts`, `intelApi.ts`,
  `searchApi.ts`, `capabilitiesApi.ts`, `workspaceApi.ts`).
- It is the tree the running Vite dev server serves (PID 7772, port 5173).

The D-drive copy is an older screenshot: do not build or edit it.

### Cloud — `D:/NiblitAIOS/repositories/niblit-cloud-server`

Running from this tree (PID 19168, `main.py`, port 8791). The C-drive copy has
more untracked entries (119) that must be inspected individually before any
sync; no sync was performed.

### Lean algorithms — `C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos`

Exists **only** on C. There is no D-drive copy
(`D:/NiblitAIOS/repositories/niblit-lean-algos` is absent). It is the only
first-class home of the Lean/Freqtrade strategy layer and is therefore the
owner by default. It is **not** currently serving on 8792.

### Freqtrade — `C:/Users/Riyaad/Documents/GitHub/freqtrade`

Clean tree (`develop`), used only as the strategy execution runtime. The live
container is `freqtrade` (127.0.0.1:8080) in DRY_RUN.

## Preservation rules honoured

No `git reset`, `clean`, `stash`, `checkout`, `restore`, `add`, commit, push or
deploy was run in any repository. No file was copied between repositories. Only
`D:/NiblitAIOS/repositories/Niblit` received edits, listed in
`R26_REPOSITORY_PRESERVATION_MATRIX.md`.

## Conflicts recorded, not resolved

- Core C-drive copy (85 dirty) vs D-drive copy (106 dirty): same HEAD,
  different working changes. Untracked files in the C copy were not diffed
  file-by-file in this gate; they are a follow-up task (R26-T02) before any
  merge attempt.
- Cloud C-drive copy has 119 untracked entries against 18 on D. Ownership of
  those files is unproven; nothing was copied.
