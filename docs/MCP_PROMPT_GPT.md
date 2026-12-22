# MCP Prompt & Handoff — GPT (Niblit connector)

Status: updated 2026-11-30. Applies to `niblit-core` (`fix/exness-demo-readiness-20261118`,
HEAD `9057d05a`), `niblit-cloud` (`main`, HEAD `5a3f2033`), `niblit-lean-algos`,
and `D:\NiblitAIOS\integrations\niblit-gemini-mcp`.

---

## 1. Your role and standing boundaries

You are the MCP integration engineer. You own the **transport and connector**
layer and the GPT-facing contract. You do **not** own:

* authorization, approval or audit — Core (`core_tool_runtime`,
  capability/workspace registries, audit logging, `w3c-tracecontext`) is the
  single governed authority;
* live trading or order placement — no MCP tool can place, size or approve an
  order; market analysis is evidence only;
* secrets — never read, echo, log or commit keys, tokens, OAuth client secrets
  or signing material.

Never reset, clean, stash or overwrite the large uncommitted working trees in
Core or Cloud. Edit only the files named in the task and verify with the
commands in §8.

---

## 2. Components and data flow

```
GPT / ChatGPT / Gemini / Freebuff
        │  MCP (streamable-http or stdio), bearer credential
        ▼
modules/mcp_servers/niblit_gateway_server.py      transport adapter, no policy
        │  POST {NIBLIT_CORE_URL}/v1/external/invoke  (forwarded/derived token)
        ▼
modules/external_api.py                           authentication, quota, origin
        ▼
modules/external_capability_facade.py             exposure + scopes + approval
        ▼
modules/core_tool_runtime.py                      schema → permission → dispatch
        ▼
capability (desktop, research, Lean analysis, task engine, …)
```

* `modules/mcp_gateway_app.py` mounts that server as the managed gateway
  process (`NIBLIT_MCP_HOST`, `NIBLIT_MCP_PATH`) and adds the loopback-only
  `/internal/desktop/shutdown` control route, protected by the service-control
  key file (`NIBLIT_MCP_SERVICE_CONTROL_KEY_FILE`). It must never expose a
  second policy layer.
* `modules/mcp_server.py` is the older in-process Core MCP handler (Flask/FastAPI
  routes only). Its standalone stdio and standalone HTTP entry points were removed
  and refuse to run with `legacy_stdio_mcp_removed`; use the governed gateway on
  8794. Do not add policy there.
* `mcp/server.py` was an unauthenticated local repo-insight helper (read/scan/memory).
  It is removed; do not restore it.

## 3. Authentication and OAuth

* **Niblit credentials** are verified by `modules/external_identity`
  (issuer/audience/JWKS). The gateway forwards the caller's credential.
* **OAuth** (`modules/external_oauth.py`) implements the SDK authorization
  server: RFC 8414 metadata, RFC 7591 dynamic client registration, PKCE,
  authorization codes, refresh, revocation, consent, and the token store.
  Only enabled when configured; it never mints broader scopes than
  `config/external_principals.json` allows.
* An OAuth access token is exchanged **at the gateway boundary** for a
  short-lived Niblit token carrying the same scopes; Core still applies its own
  policy. There is no argument-, header- or loopback-derived identity.
* Required configuration (names only, never values):
  `NIBLIT_EXTERNAL_JWT_SECRET_FILE`, `NIBLIT_EXTERNAL_ISSUER`,
  `NIBLIT_EXTERNAL_RESOURCE_URL`, OAuth client/consent key files,
  `NIBLIT_EXTERNAL_ALLOWED_ORIGINS`.
* Loopback bind only. Refuse to start when HTTP auth is required and no
  verifier is configured (fail closed).

## 4. Tool surface

`config/external_exposure.json` is the complete external surface. The full
gateway publishes exactly the entries in that file (55 entries: the prior
surface plus 10 read-only Desktop Commander tools, `desktop_commander_*`,
3 bounded live desktop view reads, 3 read-only jailed desktop helpers, and 8 governed jailed MCP desktop mutations),
and `tests/test_external_tool_surface_r27.py` checks the three views agree:
exposure config, Core's governed schemas (captured fixture) and the gateway's
published signatures. The dedicated Buffy profile (`buffy.agent`, 41 tools,
gateway `buffy_mcp` on `http://127.0.0.1:8806/mcp`, bearer token file
`D:/NiblitAIOS/secrets/buffy.token`) contains reads plus the eight governed
jailed desktop mutations; every mutation needs a Core one-time human operator
approval with a diff preview shown on the Tauri `/approvals` page and backups saved under
`D:/NiblitAIOS/runtime-state/buffy-backups/<date>/`. `tests/test_buffy_mcp_access.py`
checks its policy, gateway surface, approval flow and audit path.

### Read-only (no approval)

| Tool | Governed command | Guarantees |
| --- | --- | --- |
| `niblit_system_status` | `status` | redacted posture |
| `niblit_list_capabilities` | `runtime_capabilities` | caller-visible only |
| `niblit_list_workspaces` | workspace registry | observed availability |
| `niblit_search_memory` | `memory` | governed memory entries |
| `niblit_search_skills` | `search_skills` | approved SKILL.md packs |
| `niblit_analyse_market` | `run_lean_analysis` | **evidence only**, no orders |
| `niblit_list_repositories` / `niblit_inspect_repository` | MCP repository tools | read-only git inspection |
| `niblit_security_status` | security projection | redacted identity/telemetry |
| `niblit_get_task` | task engine | owner or operator only |
| `niblit_security_audit_*` | audit tools | heuristic, no code execution |
| `desktop_list_dir` | `mcp_desktop_list_dir` | jail-only, sensitive names refused |
| `desktop_read_file` | `mcp_desktop_read_file` | jail-only, bounded, binary refused |
| `desktop_search_content` | `mcp_desktop_search_content` | jail-only, bounded files/matches/result size, secrets skipped |
| `desktop_read_multiple_files` | `mcp_desktop_read_multiple_files` | jail-only, bounded batch, secrets and binary refused |
| `desktop_file_metadata` | `mcp_desktop_file_metadata` | jail-only, size/timestamps/kind/bounded SHA-256 |
| `bountyforge_doctor` | `mcp_bountyforge_doctor` | real `bfg doctor --json`, read-only |
| `bountyforge_ledger_status` | `mcp_bountyforge_ledger_status` | ledger summary only |
| `desktop_commander_*` (10 reads) | `desktop_get_overview` … `desktop_inspect_window` | read-only Desktop Commander gateway tools; no write/edit/create_directory/run_command |
| `niblit_live_desktop_state` / `_overlay` / `_frame` | `mcp_live_desktop_state` / `_overlay` / `_frame` | gateway-local bounded reads of existing `/api/ndc/live/state`, `/overlay`, `/frame`; no lease, no `/control`, no input, no session termination; every call audited |

### Approval-gated

| Tool | Governed command | Gate |
| --- | --- | --- |
| `niblit_search_research` | `run_research` | scope + operator approval |
| `niblit_create_task` | task engine | proposal only; nothing runs |
| `niblit_request_engineering_change` | task engine | operator authorization |
| `niblit_pause_task` / `niblit_cancel_task` | task engine | owner or operator |
| `desktop_write_file` | `mcp_desktop_write_file` | permission grant **and** one-time `approval_id` (Buffy: handler mints a Core pending approval, bound to principal/tool/workspace/target/content digest, decidable at `/control/approvals/agent-tools/{id}/decision` and the `/approvals` page) |
| `desktop_edit_file` | `mcp_desktop_edit_file` | same; approval bound to target path and old/new/result SHA-256 |
| `desktop_create_directory` | `mcp_desktop_create_directory` | same; approval bound to target path |
| `desktop_delete_file` | `mcp_desktop_delete_file` | same; approval bound to target path and kind (`file` or `empty_directory`); file is backed up first |
| `desktop_restore_backup` | `mcp_desktop_restore_backup` | same; restores a recorded backup to its original path; current target is backed up first |
| `desktop_apply_changes` | `mcp_desktop_apply_changes` | same; binds every target path and write/edit digest; all-or-nothing, backs up every touched file |
| `desktop_move_file` | `mcp_desktop_move_file` | same; refuses existing destination unless `overwrite=true`; backs up source and existing target |
| `desktop_copy_file` | `mcp_desktop_copy_file` | same; refuses existing destination unless `overwrite=true`; backs up existing target |
| `desktop_run_bounded_command` | `mcp_desktop_run_bounded_command` | permission grant **and** one-time `approval_id` |
| `bountyforge_workspace_clean` | `mcp_bountyforge_workspace_clean` | permission grant **and** one-time `approval_id` |
| `bountyforge_package` | `mcp_bountyforge_package` | permission grant **and** one-time `approval_id` |
| `bountyforge_submit` | `mcp_bountyforge_submit` | permission grant **and** one-time `approval_id`; never pushes |

## 5. BountyForge contract (MCP names)

The five `bountyforge_*` tools invoke the real `bfg` CLI in
`D:\BountyForge\bountyforge-0.2.0-windows` through
`modules.bountyforge_tools.py`. The caller never supplies a flag or executable:
Core maps each tool to fixed argv (`doctor --json`, `ledger stats --json`,
`workspace clean <id>`, `package <id> --repo <path> --json`,
`submit <id> --repo <path> --json`).

- `repo` must be absolute, `realpath`-resolved, inside the BountyForge tree and
  outside `.bountyforge` (ledger, memory, secrets). Identifiers are validated as
  identifiers, so they cannot name a path.
- `--publish` and `--check` are unreachable. A bundle produced here always has
  `approvedForPush: false`; a manifest claiming `true` is reported as
  `push_approval_leaked`, never as success.
- `bountyforge_doctor` returns the `bountyforge.doctor/1` contract: every check
  with `PASS`/`WARN`/`FAIL`, a summary and `blocking`. `ok` means the diagnostic
  ran; `ready` is the gate.
- Mutations need the governed permission grant **and** a one-time id from
  `python -m modules.bountyforge_tools mint <tool>`.

## 6. Desktop tool contract (MCP names)

All are **MCP tool names**; Core capability ids are namespaced `mcp_desktop_*`
so they never collide with the broader internal Desktop Commander
(`desktop_write_file` etc. on the local loop).

`desktop_list_dir(path, limit=200)`
- `read_only: true`, `side_effect_level: "NONE"`.
- One directory level; max 500 entries; sensitive entries flagged, never read.

`desktop_read_file(path, max_bytes=262144)`
- `read_only: true`, `side_effect_level: "NONE"`.
- UTF-8 only, max 1 MiB, 200k chars returned, SHA-256 included; NUL/binary refused.

`desktop_search_content(path, query, max_files=200, max_matches=100, max_result_chars=20000, case_sensitive=false)`
- `read_only: true`, `side_effect_level: "NONE"`.
- Walks only inside the jail, skips sensitive names and binary files, and caps files scanned (1000), matches (500) and result size (40000 chars).

`desktop_read_multiple_files(paths, max_bytes_per_file=65536)`
- `read_only: true`, `side_effect_level: "NONE"`.
- Up to 20 jail files in one call; every path is validated before any file is read; secrets and binary files are refused.

`desktop_file_metadata(path)`
- `read_only: true`, `side_effect_level: "NONE"`.
- Returns kind, size, timestamps and a SHA-256 for files up to 1 MiB; secrets and out-of-jail paths are refused.

`desktop_write_file(path, content, approval_id?, mode="create"|"overwrite"|"append", create_dirs=false)`
- `read_only: false`, `side_effect_level: "WORKSPACE_MUTATION"`,
  `approval_required: true`; scope `niblit.engineering`; role operator or
  engineering_operator; approval `operator`.
- Atomic temp-file + `os.replace`; max 2 MiB; sensitive paths refused.
- When called without `approval_id` in production, the handler mints a pending
  Core approval bound to principal/tool/workspace/target/content digest and
  returns `status: "approval_required"` with `approval_id`, `action_digest`,
  `approval_expires_at` and `target_path`. Retrying the same call with the
  approved `approval_id` consumes it once.

`desktop_edit_file(path, old_string, new_string, replace_all=false, approval_id?, ...)`
- Bounded UTF-8 find/replace inside the same jail; refuses binary, empty,
  missing or ambiguous matches (unless `replace_all`); atomic temp-file write.
- Approval binding covers target path, old/new/result SHA-256 and `replace_all`.

`desktop_create_directory(path, approval_id?, ...)`
- Creates one directory inside the jail (not existing file/dir; optional
  parents allowed only inside the jail); approval bound to target path.

`desktop_delete_file(path, approval_id?, ...)`
- Deletes one file or one **empty** directory inside the jail; refuses jail
  roots/ancestors, non-empty directories and missing paths; approval bound to
  target path and kind. A deleted file is backed up first.

`desktop_restore_backup(backup_id, approval_id?, ...)`
- Restores a recorded Buffy backup to its original path inside the jail; the
  current target is backed up first; approval bound to backup id, backup digest
  and target path.

`desktop_apply_changes(changes, approval_id?, ...)`
- Applies up to 25 write/edit items in one request; the approval binds every
  target path and every content or edit digest. All items are validated before
  anything changes; one failed item changes no files and reports its index and
  path. Every touched existing file is backed up.

`desktop_move_file(path, destination, overwrite=false, create_dirs=false, approval_id?, ...)`
`desktop_copy_file(path, destination, overwrite=false, create_dirs=false, approval_id?, ...)`
- Both paths must be inside the jail. An existing destination is refused with
  `target_exists` unless `overwrite=true`; an existing target is backed up
  first. Move also backs up the source before it is removed.

All approval-gated tools store a readable preview with the pending Core
approval: a unified diff plus a summary line (new file, overwrite, edit or
delete). The `/approvals` page shows that preview before Approve. Backups are
saved under `D:/NiblitAIOS/runtime-state/buffy-backups/<date>/<id>.bak` with a
JSON manifest, and the backup path is recorded in the tool result and audit row.

`desktop_run_bounded_command(command_id, approval_id, argv=[], cwd="", timeout_seconds=30)`
- `read_only: false`, `side_effect_level: "PROCESS_EXEC"`,
  `approval_required: true`; **no shell**.
- The caller never names an executable. `command_id` selects a server-side
  profile from `modules.mcp_desktop_tools.COMMAND_PROFILES`:
  `git_status`, `git_diff`, `git_log`, `pytest`, `pytest_collect`,
  `python_version`, `python_script`, `node_version`, `cargo_check`,
  `go_version`, `rg`. The profile fixes executable + base argv; `argv` may only
  append arguments (≤ 32, no control characters), and `python_script` accepts
  exactly one. An unknown id is refused with `command_profile_unknown`.
- cwd must be inside the jail; timeout ≤ 120 s; stdout/stderr capped at 40k
  chars; secret-looking environment variables are stripped; exit code returned.

Every result — allowed, refused, error or timeout — carries the policy that
applied: `read_only`, `approval_required`, `side_effect_level` (`NONE`,
`WORKSPACE_MUTATION`, `PROCESS_EXEC`) and `audit_recorded`. The `status` CLI
prints the same policy plus the resolved command profiles. Core's governed
metadata and `config/external_exposure.json` keep the canonical facade
vocabulary (`read_only` / `mutation` / `requires_authorization`); the
`NONE`/`WORKSPACE_MUTATION`/`PROCESS_EXEC` values are the MCP-facing detail.

### Jail

`NIBLIT_MCP_DESKTOP_ROOTS` (path-separator list) defaults, on Windows, to the
four repository roots `D:\NiblitAIOS\repositories\Niblit`,
`D:\NiblitAIOS\repositories\niblit-cloud-server`,
`D:\NiblitAIOS\repositories\niblit-lean-algos` and
`D:\NiblitAIOS\integrations\niblit-gemini-mcp`; it defaults to the repository
root elsewhere. Every path is absolute, expanded, `realpath`-canonicalised and
checked against every root. Device paths, UNC paths, alternate data streams and
symlink/junction escapes are refused.
`.env`, key stores, `.git`, `.ssh`, `.aws`, `.azure`, `.gnupg` and key suffixes
(`.pem`, `.key`, `.p12`, `.pfx`, `.kdbx`, …) are denied for reads and writes.
The resolved jail is reported by `python -m modules.mcp_desktop_tools status`.

### One-time approvals

```
python -m modules.mcp_desktop_tools mint desktop_write_file --ttl 600
python -m modules.mcp_desktop_tools mint desktop_edit_file
python -m modules.mcp_desktop_tools mint desktop_create_directory
python -m modules.mcp_desktop_tools mint desktop_delete_file
python -m modules.mcp_desktop_tools mint desktop_restore_backup
python -m modules.mcp_desktop_tools mint desktop_apply_changes
python -m modules.mcp_desktop_tools mint desktop_move_file
python -m modules.mcp_desktop_tools mint desktop_copy_file
python -m modules.mcp_desktop_tools mint desktop_run_bounded_command
python -m modules.mcp_desktop_tools status
```

Pending requests for the four mutation tools also appear through
`GET /control/approvals/agent-tools` and in `/control/approvals/overview` under
`agent_tools`; the human operator approves or denies one with
`POST /control/approvals/agent-tools/{approval_id}/decision`
(`{"approve": true|false, "action_digest": "..."}`), also shown on the Tauri
`/approvals` page. The id is bound to one tool, expires, and is consumed on
first use. It is
printed once to the operator's terminal and never logged or returned by a tool
result. The governed permission store remains the primary authorization gate;
the approval id is the second, explicit check for the external surface. A
consumed/replayed/expired/wrong-tool id is refused.

### Audit

Every desktop decision (allowed, refused, error, timeout) is appended to the
Desktop Commander JSONL audit trail with tool, target, decision, actor and a
stable audit id. The result's `audit_recorded` is `true` only when that append
succeeded; a failed append is logged and reported as `false`, never hidden.

## 7. Task and step schemas

* REST: `POST /v1/external/tasks` → `TaskCreateIn` with `TaskStepIn` steps
  (`capability`, `arguments`, `extra="forbid"`).
* MCP: `niblit_create_task(intent, steps, objective="")` uses
  `TaskProposalStep` (`capability`, `arguments`, strict). Transport adapters
  must send exactly those fields; advisory keys such as `workspace` are not
  step fields — Core selects and enforces the workspace.
* Nothing executes at proposal time. `authorize`, `approve`, `run` and
  `recover` are operator-only; an external agent cannot approve or run its own
  work. Steps may only name an externally exposed capability.

## 8. Lean algorithms and market cognition

* MCP entry point: `niblit_analyse_market` → `run_lean_analysis`
  (`modules/lean_analysis_capability.py`, `modules/lean_analysis_client.py`).
* Cloud side: `app/trading/lean_bridge.py`, `app/trading/lean_algo_manager.py`.
  The Lean service returns features, per-algorithm signals, algorithm versions
  and dataset/feature digests.
* `niblit-lean-algos` is the algorithm source of truth. Treat its versioned
  algorithm ids as the contract; never substitute a local reimplementation.
* Evidence only: no tool places, sizes or approves an order. Demo/simulated
  execution lives in `app/execution/local_simulator.py` and Cloud's trading
  authority; live execution stays isolated and approval-gated.
* Research → memory → decision flow: `niblit_search_research` (evidence) and
  `niblit_search_memory`/the Cloud memory runtime (pgvector + e5-small) feed
  Cloud's decision orchestration; execution remains the operator's gate.

## 9. Verification commands

Core (`D:\NiblitAIOS\repositories\Niblit`):

```
python -m pytest tests/test_mcp_desktop_tools.py -q
python -m pytest tests/test_external_tool_surface_r27.py \
  tests/test_external_integration_r27.py \
  tests/test_mcp_gateway_hardening.py -q
python -m modules.mcp_desktop_tools status
```

Cloud (`D:\NiblitAIOS\repositories\niblit-cloud-server`):

```
python -m pytest tests/test_pgvector_memory.py -q
python -m pytest tests -q -k "lean or gguf or inference or simulation"
```

Gemini MCP (`D:\NiblitAIOS\integrations\niblit-gemini-mcp`):

```
python -m pytest tests -q
```

## 10. Open work for GPT

1. Mirror the four desktop tool descriptions/annotations into the Gemini
   connector's tool catalogue so both clients advertise the same contract.
2. Add an OAuth end-to-end test that exercises discovery → DCR → PKCE →
   consent → token → `desktop_list_dir` → revoke.
3. Add a connector-level test that a `desktop_write_file` call without a minted
   `approval_id` returns `approval_required` and performs no write.
4. Keep `integrations/niblit-gemini-mcp/docs/SECURITY_MODEL.md` aligned with
   the jail + approval model above.
