# BountyForge ⇄ Niblit integration

Status: 2026-12-01. Canonical tree: `D:\BountyForge\bountyforge-0.2.0-windows`
(unversioned working copy). Authority: `niblit-core`.

BountyForge stays the single owner of its workflow — the `bfg` CLI, the SQLite
ledger, the verification gate and the submission bundle. Niblit does not
re-implement any of that. It exposes the real CLI as governed capabilities and
MCP tools, and Core remains the one authority that authorizes, correlates and
audits every call.

## Layers

```
MCP client ──► modules/mcp_servers/niblit_gateway_server.py   (transport, tool list)
                    │  POST /v1/external/invoke + W3C traceparent
                    ▼
              modules/external_capability_facade.py            (OAuth principal, scopes,
                    │                                            roles, workspaces, approval,
                    │                                            idempotency, audit)
                    ▼
              modules/core_tool_runtime.py                     (one governed loop:
                    │  register_bountyforge_tools + COMMAND_PERMISSION_ACTIONS
                    │  + GOVERNED_COMMAND_METADATA)
                    ▼
              modules/bountyforge_tools.py                     (path jail, fixed argv,
                    │                                            one-time approvals, audit)
                    ▼
              node bin/bfg.js <fixed action>                   (the real CLI, no shell)
```

There is no second executor: the LLM tool loop, the Command tab and the MCP
surface all dispatch the same registered capability.

## Capabilities

| Tool | Canonical capability | Executor | `read_only` | `side_effect_level` | Approval | Scope |
| --- | --- | --- | --- | --- | --- | --- |
| `bountyforge_doctor` | `niblit.bountyforge.doctor` | governed | `true` | `NONE` | none | `niblit.read` |
| `bountyforge_ledger_status` | `niblit.bountyforge.ledger.status` | governed | `true` | `NONE` | none | `niblit.read` |
| `bountyforge_workspace_clean` | `niblit.bountyforge.workspace.clean` | governed | `false` | `WORKSPACE_MUTATION` | operator + `approval_id` | `niblit.read`, `niblit.engineering` |
| `bountyforge_package` | `niblit.bountyforge.package` | governed | `false` | `WORKSPACE_MUTATION` | operator + `approval_id` | `niblit.read`, `niblit.engineering` |
| `bountyforge_submit` | `niblit.bountyforge.submit` | governed | `false` | `WORKSPACE_MUTATION` | operator + `approval_id` | `niblit.read`, `niblit.engineering` |

Loop names are namespaced (`mcp_bountyforge_doctor`, …) so they cannot collide
with the R22 Desktop Commander or the R27/R28 Niblit tools. Transport names are
the `bountyforge_*` ids above, matching the `desktop_*` convention.

Mutation permission actions are per operation, never one blanket grant:

```
mcp_bountyforge_workspace_clean → command.bountyforge_workspace
mcp_bountyforge_package         → command.bountyforge_package
mcp_bountyforge_submit          → command.bountyforge_submit
```

## `bountyforge.doctor/1`

`bfg doctor --json` emits:

```json
{
  "contract": "bountyforge.doctor/1",
  "version": "0.2.0",
  "ok": true,
  "status": "warn",
  "checkedAt": "2026-12-01T00:00:00.000Z",
  "summary": {"pass": 9, "warn": 2, "fail": 0, "total": 11},
  "checks": [{"name": "model", "status": "WARN", "detail": "...", "fail": false}],
  "config": {"model": {"provider": "ollama", "apiKey": "<redacted>"}}
}
```

- `ok` — the diagnostic ran (the process exited 0 or 1 with a contract).
- `ready` (added by the capability) — no check reported `FAIL`. This is the gate.
- `status` — `pass`, `warn` or `fail`.
- `blocking` (added by the capability) — the names of the failing checks.

The capability returns `ok: true` for a `fail` diagnostic, because the
diagnostic itself succeeded; callers must read `ready`/`status`. `config` is
only returned when `include_config: true` is passed, and is redacted by
BountyForge before it leaves the process.

### Checks and remediation

| Check | Meaning | Remediation |
| --- | --- | --- |
| `node` | Node >= 20.11 | Install Node >= 20.11. |
| `git` | Git resolved (Windows fallback included) | Install Git for Windows. |
| `home` | `.bountyforge` state directory | Fix permissions or set `BOUNTYFORGE_HOME`. |
| `config` | Config/env precedence | Inspect `bfg config` (secrets redacted). |
| `model` | Local Ollama chat/embedding model | `ollama serve`; `ollama pull qwen3:8b`; `ollama pull nomic-embed-text`. |
| `source:opire`, `source:github` | Connector diagnostics | Check connectivity; a GitHub token raises the rate limit. |
| `skills`, `plugins` | Pack/plugin loading | Fix the offending pack; never disable the loader. |
| `ledger` | SQLite ledger readable | Repair the ledger; never delete it to silence a read error. |
| `memory` | `memory/entries.jsonl` | Informational. |

A missing `ollama.exe` on `PATH` is not fatal: the check reports `WARN` with
the exact reason when `127.0.0.1:11434` is unreachable, and `PASS` when the
configured model is listed.

## Path jail and argument surface

- Root: `NIBLIT_BOUNTYFORGE_ROOT`, default `D:/BountyForge/bountyforge-0.2.0-windows`,
  `realpath`-resolved; it must exist and contain `bin/bfg.js`.
- `repo` must be absolute, `realpath`-resolved, inside the root, and not inside
  `.bountyforge` (ledger, memory, secrets). UNC paths, device paths, alternate
  data streams and sensitive filenames are refused.
- Identifiers must match `^[A-Za-z0-9][A-Za-z0-9._:-]{0,150}$`, so they cannot
  name a path.
- The caller never supplies a flag. Actions map to fixed argv:

| Action | Fixed argv |
| --- | --- |
| `doctor` | `doctor --json` |
| `ledger_stats` | `ledger stats --json` |
| `workspace_clean` | `workspace clean <id>` |
| `package` | `package <id> --repo <path> --json` |
| `submit` | `submit <id> --repo <path> --json` |

`--publish` and `--check` are unreachable. A submission produced through this
surface always carries `approvedForPush: false`; if a manifest ever claims
`true`, the capability reports `push_approval_leaked` and `ok: false` instead of
passing the bundle through.

## Approvals

```
python -m modules.bountyforge_tools mint bountyforge_package [--ttl 600]
python -m modules.bountyforge_tools status
```

The id (`bfgappr-…`) is bound to one tool, expires, is consumed on use and is
never logged. It is the second, explicit check on the external surface; Core's
governed permission store remains the primary gate. Both must pass.

## Auditing and correlation

Every decision — allowed, refused, timeout, error, gate verdict — is appended to
the Desktop Commander audit trail with the tool, decision, actor, target and a
bounded detail. The facade additionally records its own row with the request id,
W3C `trace_id`, principal, workspace, capability id and approval id. Every result
carries `read_only`, `approval_required`, `side_effect_level` and
`audit_recorded` so a client can display the policy that actually applied.

## Skill

`skills/bountyforge-workflow/SKILL.md` (+ `manifest.json`) documents when to run
`doctor` versus the read-only ledger/scan tools versus the approval-gated
workflow, how to read `PASS`/`WARN`/`FAIL`, and the reporting fields. Skill text
is guidance, never authority.

## End-to-end flow

1. `bountyforge_doctor` → require `ready: true`; report every `WARN`.
2. `bountyforge_ledger_status` → choose a bounty id.
3. Read-only scans (`repo_health_scan`, `saml_static_scan`) as needed.
4. Mint an approval; `bountyforge_package` → inspect `gate_verdict`, tests and
   `approvedForPush: false`.
5. Mint an approval; `bountyforge_submit` → still `approvedForPush: false`. A
   human decides whether to push.
6. Mint an approval; `bountyforge_workspace_clean` → ledger records
   `meta.workspace.status = cleaned`.

## Tests

- `tests/test_bountyforge_tools.py` — jail, approvals, single-use ids, the
  `--publish`/`--check` invariant, `push_approval_leaked`, doctor readiness.
- `tests/test_external_tool_surface_r27.py` — exposure, gateway and Core agree.
- `tests/test_mcp_gateway_hardening.py` — read-only annotations and scopes.
- BountyForge: `tests/cli.test.js` covers `doctor --json`, package/submit and
  `workspace clean`.

## Known limits

- `bfg package`/`submit` may need a model for agentic execution; without one the
  CLI refuses with exit 3 (no patch) or blocks at the gate (exit 4). Both are
  reported faithfully, never as success.
- The tool surface never pushes. `--publish` remains a human CLI action.
