# ADR 20261128G — R22 unified desktop experience and governed Desktop Commander

Status: accepted for R22 (uncommitted working tree)
Supersedes nothing; extends `ADR_20261128F_R21_four_pillar_integration.md`.

## Context

R21 delivered four working pillars but the desktop was a row of tabs, Chat could
not reliably reach tools, Search did not exist as a workspace, and the Command
surface was an unstructured text console. R22 had to make the desktop one
operating environment without creating a second Internet Manager, tool registry,
command executor or desktop automation service (GOV-01).

## Decisions

1. **One capability registry.** Desktop Commander tools are registered on the
   existing `LlmToolLoop` (`register_desktop_commander`) and therefore appear in
   the existing governed-command surface (`/api/commands/governed`,
   `/api/commands/execute`). Chat, Command and workspaces all resolve the same
   tool identity. The loop exposes underscore names (`desktop_inspect_repository`)
   because model tool names cannot contain dots; the gateway keeps dotted ids
   (`desktop.inspect_repository`). Mapping is one-directional and tested.
2. **Native gateway, not a proxy.** `modules/desktop_commander.py` is the single
   policy *and* execution boundary. It is a native Core subsystem, not a second
   service: the HTTP surface (`modules/desktop_commander_api.py`) and the tool
   loop both call the same `execute()` with the same validation and audit.
3. **Workspace root is configuration, never a literal.** Resolution order is
   `NIBLIT_WORKSPACE_ROOT`, then `<NIBLIT_DATA_DIR>/workspace`, canonicalised with
   `os.path.realpath` and created if absent. Observed root in this runtime:
   `D:\NiblitAIOS\r21-data\workspace`.
4. **Write boundary at the gateway, not in `allowedDirectories`.** Official
   Desktop Commander documentation states that its directory allow-list does not
   constrain terminal commands. R22 therefore enforces the boundary in Core:
   destination canonicalisation, traversal/UNC/device refusal, sensitive-path
   refusal, workspace containment for writes, workspace-contained cwd and an
   executable allow-list plus metacharacter refusal for commands.
5. **Search reuses the Internet Manager.** `ResearchOrchestrator.discover()` runs
   the existing plan → provider → acquisition → extraction → passage pipeline and
   returns results without mutating stored research. Seed URLs are request-scoped
   instead of being installed into the shared provider list.
6. **Honest relevance.** Provider hits that share no term with the objective are
   dropped and reported (`rejected_irrelevant`, with URLs) rather than rendered.
   When lexical retrieval matches nothing but passages exist, the UI labels the
   fallback as not relevance-ranked (`degraded: true`).
7. **Workspace availability is backend-authoritative.** `modules/workspace_registry.py`
   probes real dependencies; the launcher renders `/api/workspaces` and never
   invents availability. 22 workspaces are registered.

## Consequences

- One implementation of every capability; no duplicated executor.
- The write boundary is testable without the UI: 17 boundary tests plus two
  live refusals (outside workspace, device path).
- Command execution stays deliberately narrow (workspace cwd, allow-listed
  binaries) so it cannot become a write bypass. This is a limitation as much as
  a control; a denied command is reported as denied, never silently rewritten.
- The desktop workspace itself is the only writable location by default; the
  user must approve any future widening through policy, not through a flag on a
  single request.

## Not decided / not delivered

- MCP client or gateway (Phase J): **not implemented**. The gateway exposes a
  native HTTP contract; no MCP server or client was added, so no protocol claims
  are made.
- UI Automation desktop observation (windows, UI trees): **not implemented**.
  The gateway's observation is filesystem/process/repository based.
- Model-driven tool selection in Chat: **unverified** — no chat weights on this
  machine, so selection was exercised through the governed command surface.
