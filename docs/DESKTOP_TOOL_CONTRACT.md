# Niblit Desktop Tool Contract

## Authority and trust boundaries

Niblit Core is the sole execution, authorization, workspace-selection and audit authority. MCP servers, external agents, mobile applications and desktop presentation clients are transports or user interfaces. They do not mint production privileges or bypass Core policy.

The four repository roots are the only default writable/readable workspace roots:
- `D:\NiblitAIOS\repositories\Niblit`
- `D:\NiblitAIOS\repositories\niblit-cloud-server`
- `D:\NiblitAIOS\repositories\niblit-lean-algos`
- `D:\NiblitAIOS\integrations\niblit-gemini-mcp`

All paths must be canonicalized before authorization and checked for containment after symlink/junction resolution. Sensitive files and credential stores are denied without reading their contents. Dirty and untracked work is preserved; no reset, clean, stash, checkout, stage, commit or delete is implied by a tool request.

## Effect classification

| Capability | Read-only | Side effect | Approval |
|---|---:|---|---:|
| `desktop_list_dir` | yes | `NONE` | no |
| `desktop_read_file` | yes | `NONE` | no |
| `desktop_write_file` | no | `WORKSPACE_MUTATION` | yes |
| `desktop_run_bounded_command` | no | `PROCESS_EXEC` | yes |
| `bountyforge_doctor` | yes | `NONE` local; optional bounded network reads | no |
| BountyForge package/submit/cleanup | no | `WORKSPACE_MUTATION` | yes |

The desktop command surface accepts only server-defined profiles: `git_status`, `git_diff`, `git_log`, `pytest`, `pytest_collect`, `python_version`, `python_script`, `node_version`, `cargo_check`, `go_version`, and `rg`. The executable and base argv are server-owned. Arguments are validated against denied flags, path-valued flags, operand profiles, timeout/output limits and the selected root.

## BountyForge doctor boundary

The Core-facing doctor invocation is `bfg doctor --json --no-sources`. It must not create the BountyForge home, perform filesystem write probes, open/migrate SQLite, or import/execute plugin modules. It may inspect path and directory metadata and existing file presence only. The standalone CLI can optionally make bounded outbound HTTP GET probes; the report must list those probes under `effects.external_network_probes`. A Core MCP invocation disables source probes by default.

Plugin manifests and directories are untrusted input. Metadata inspection is allowed; importing plugin entrypoints is arbitrary code execution and is not part of doctor. Any plugin execution must use a separately registered, role/scope/workspace-governed capability.

## Approval and audit requirements

A mutation must be authorized by Core's operator permission/approval lifecycle before dispatch. A tool-local approval cache is not an authority and must never be used to grant production execution. Approval binding must include the authenticated principal, capability/tool, canonical workspace root, and a canonical SHA-256 digest of the complete target and arguments (including file content hash or command id plus argv). Approval is single-use, TTL-limited, and fails closed on principal/tool/workspace/digest mismatch.

Every decision must be correlated with the active W3C trace context and written to Core's canonical capability registry/audit trail. `audit_recorded` is true only when the canonical Core record is durably written. Mutation dispatch must be refused before side effects if the required audit path is unavailable. Do not expose approval IDs, credentials or secret-bearing diagnostics in audit views.

## Remote desktop and WoL boundary

Read-only screen inspection is a separate capability from keyboard, mouse, window or command input. Input and command execution require Core approval, a bound session/workspace/target digest, bounded duration and output/frame rate, cancellation, and an audit receipt. WoL requests are restricted to registered host/MAC/subnet pairs, rate-limited, approval-gated and audited. A successful packet dispatch is not proof that the desktop is online; reachability transitions must be independently observed.

## UI and accessibility boundary

Ambient backgrounds and translucency are presentation only; they cannot change authorization state. Contrast must be computed from the composited foreground/background colors using WCAG relative luminance and contrast ratio, with a high-contrast opaque fallback when the configured ratio is not met. Blur, animation and telemetry-reactive effects must respect reduced-motion and platform lifecycle/accessibility settings.


## Core approval authority implementation

Production desktop and BountyForge mutation approvals are now delegated to `modules.approval_authority`, a Core-owned SQLite authority. The database stores only a SHA-256 hash of the one-time approval reference plus the authenticated principal, tool, canonical workspace root, canonical action digest, creation/expiry and consumed status. Canonical JSON uses sorted keys and compact separators; digest comparison is constant-time. Consumption uses an immediate SQLite transaction and is single-use. Principal, tool, workspace, target/argv/content digest and TTL mismatches fail closed.

The former module-local JSON approval files are retained only for unit-test fixtures. Production code cannot enable that fixture mode through an environment variable; tests explicitly monkeypatch the fixture selector. Production issuance through the operator CLI requires an explicit principal ID, workspace root and JSON action binding. Desktop writes bind canonical target path, mode, create-dirs policy and SHA-256 content digest. Bounded commands bind command profile, complete fixed-plus-caller argv, canonical cwd and timeout. BountyForge cleanup/package/submit bind BountyForge root, workspace or bounty ID, canonical repository path and action (submit also binds `publish=false`).

Before dispatching a mutation or bounded process, the tool writes an admission receipt through Core's capability registry/audit stream. If that write fails, the mutation is refused before the side effect. The final outcome is recorded separately; `audit_recorded` remains true only if a durable admission/outcome receipt exists. The operator UI currently exposes task-step approvals only; a general-purpose visual queue for issued desktop/BountyForge approval IDs is not yet wired. Approval IDs are returned once at issuance and are never listed in metadata projections.


## BountyForge ledger status read-only boundary

The Core-facing `bountyforge_ledger_status` command uses the standalone CLI's read-only ledger stats path. The CLI special-cases `ledger stats` before normal runtime construction; it does not create the BountyForge home/memory directories. `readLedgerStats` opens an existing SQLite file with `readOnly: true`, issues SELECT-only queries, and reports missing or old schemas without enabling WAL or running migrations. Normal ledger initialization/migration remains a separate explicit workflow.

## Approval queue projection

`GET /control/mcp/desktop-approvals` lists Core-issued approvals that are pending consumption. It returns principal, tool, workspace root, action digest, issue/expiry timestamps and status; it never returns the bearer approval ID. The control UI displays this metadata queue. IDs are returned only once by the operator issuance command and are not persisted in plaintext.
