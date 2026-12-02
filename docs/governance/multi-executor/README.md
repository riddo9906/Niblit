# Niblit Multi-Executor Governance

Version: 1.0.0. Status: additive governance baseline; normalized task adapter is not yet implemented. Authority: Niblit Core.

## 1. Non-negotiable invariants

1. **One governed execution authority:** Niblit Core owns principal resolution, workspace filtering, capability registration, JSON Schema validation, permission/approval checks, dispatch and audit. Adapters transport requests; they do not execute effects.
2. **No authority by assertion:** executor labels, read_only, approval_required, side_effect_level, risk_class, approved, actor_id and requested scopes in a handoff are descriptive only. Core hydrates policy from the registered capability and authenticated principal. Unknown or stale policy means deny.
3. **Preserve work:** inspect branch, HEAD, status, tracked diff and untracked inventory before work. Never reset, clean, stash, checkout, stage, commit, delete or overwrite existing work unless the Operator explicitly authorizes that exact action.
4. **Secrets stay outside evidence:** never read, echo, log, copy, or include .env, tokens, OAuth secrets, signing keys, certificates, private keys, credential stores or secret-bearing runtime profiles. Report only safe existence/permission metadata when needed.
5. **No implicit approval:** a task proposal is not approval. Only the Operator/approval authority may approve. An executor cannot approve its own work or mint an approval.
6. **Live boundary:** no Core/Cloud/Gateway restart, MCP reload, Gemini reconnect, external push/publish, or live broker action without explicit Operator authorization. Demo/simulation is not live trading.
7. **No cross-track edits:** an executor edits only its assigned track and explicit allowed paths. Discoveries outside scope become a handoff, not opportunistic edits.

## 2. Executor responsibilities

| Executor | Owns | May do | Must not do |
|---|---|---|---|
| Operator | final authority | approve mutations, restarts, scope changes, publish, live release | delegate approval authority |
| Gemini | coordination | decompose, handoff JSON, task tracking, synthesis, read-only Niblit discovery | approve, grant scopes, execute mutations |
| GPT | niblit-mcp-gpt | gateway/OAuth, read-only scanners, step/handoff schemas, role policy, docs, focused tests | change Freebuff tracks, restart/reconnect live services |
| Freebuff | bountyforge, niblit-arch, niblit-gguf-market | scoped implementation and test execution | cross-track changes, destructive Git, secrets, live actions |
| Niblit + GGUF team | governed runtime and niblit-gguf-market | Core-mediated inference, RAG/memory retrieval, market observation, demo/simulation | bypass Core, self-approve, live order without release |

The local model team is an executor behind Core's governed tool loop, not a new authorization authority. core_tool_runtime, capability/workspace registries and audit remain authoritative.

## 3. Track isolation and workspace ownership

| Track | Primary roots | Owner | Explicit exclusions |
|---|---|---|---|
| bountyforge | D:\BountyForge\bountyforge-0.2.0-windows | Freebuff | no Git assumptions; do not touch Phase 2/3 outside assigned files |
| niblit-arch | Core + Cloud repositories | Freebuff | PGVectorStore, Core-Cloud memory and desktop MCP schemas only |
| niblit-mcp-gpt | Core, Gemini integration, BountyForge scanner paths | GPT | no GGUF, Lean trading, PGVectorStore or Phase 2/3 workspace/verify/submission changes |
| niblit-gguf-market | Core, Cloud, Lean Algos | Freebuff | GGUF routing, demo trading, Lean algorithms, market/marketing cognition |

Repository-specific rules:

- **Core** (D:\NiblitAIOS\repositories\Niblit): highest integration risk; preserve all dirty and untracked content. Review AGENTS.md, architecture records and current diffs before edits. Never overwrite a pre-existing untracked file.
- **Cloud** (D:\NiblitAIOS\repositories\niblit-cloud-server): preserve dirty inference/runtime/trading work. No independent authority or side-effect policy; consume Core contracts.
- **Lean Algos** (D:\NiblitAIOS\repositories\niblit-lean-algos): preserve strategy, bridge, dependency and test work. Quant/Lean analysis is advisory unless Core grants a specific governed capability. Demo/simulation only by default.
- **Gemini MCP integration** (D:\NiblitAIOS\integrations\niblit-gemini-mcp): treat as unversioned unless .git is positively verified. Inventory/hash files before and after; never report a Git diff where none exists. Gateway/OAuth policy remains Core-owned.
- **BountyForge** (D:\BountyForge\bountyforge-0.2.0-windows): exact installation subdirectory; no Git metadata. Treat as unversioned. Phase 2/3 files belong to the parallel Freebuff track. Compare fixtures against trusted originals/archives where available; otherwise record parity unknown, never recreate an alleged original from memory. Disclose WSL /bin/bash, EPERM cleanup and non-Git-root test limitations.

## 4. Read-only scanners versus desktop tools

| Tool family | Abstraction | Default policy |
|---|---|---|
| niblit_security_audit_list_targets, niblit_security_audit_saml_static_scan, niblit_security_audit_repo_health_scan | registered-target bounded static analysis | niblit.read, read-only, no approval |
| BountyForge saml_static_scan, repo_health_scan | plugin scans selected repository root | read-only; canonical path/symlink jail and secret exclusions |
| desktop_list_dir, desktop_read_file | low-level listing / bounded file reads | niblit.read, registered roots, bounded output, secret denylist |
| desktop_write_file | workspace mutation | engineering scope + Operator approval bound to exact target/content |
| desktop_run_bounded_command | process execution | engineering scope + Operator approval + server-side command ID allowlist; no raw shell |

Recommended workflow: discover targets → high-level scan → inspect only necessary safe source via bounded desktop read → create a proposal/handoff → Operator approves exact mutation → implement in assigned track → focused tests → report evidence. A scanner finding never authorizes a write.

## 5. Identity, role, scope and denial contract

1. Verify bearer token signature/opaque-token lookup, issuer http://127.0.0.1:8794, audience niblit-mcp-gateway, expiry, issued-at/not-before, subject and configured lifetime bounds. Invalid, expired, wrong issuer/audience, revoked or unconfigured credentials fail closed.
2. Resolve the verified subject to an explicit configured principal. Effective scopes are the intersection of token scopes and the principal's configured maximum; missing scope never inherits privileges.
3. Filter workspaces and capabilities using Core registries.
4. Resolve requested tool to a registered capability. Check role, scope, workspace, availability and authoritative policy.
5. Validate arguments against the capability's registered JSON Schema.
6. Require valid Operator approval for consequential effects. Caller-provided governance flags never satisfy this check.
7. Dispatch through Core's governed runtime and record outcome.

gemini.collaborator is niblit.external_agent with exactly niblit.read. It may read allowed status/workspace/capability and security-audit surfaces. It may not create/control tasks unless a separate approved policy grants the relevant scope; it may not call desktop_write_file, desktop_run_bounded_command, niblit.approve, trading execution, credential/configuration or publish tools.

A role/scope denial is fail-closed: HTTP 403, stable reason role_not_permitted, audit_recorded true when the audit store is available. Record request ID, trace ID, principal ID, capability ID, authorization outcome and reason code. Never record token, authorization header, secret-bearing arguments, sensitive absolute paths or secret values. Audit persistence failure never converts denial into allow.

## 6. W3C trace and audit requirements

- Accept only syntactically valid W3C traceparent; bound and validate tracestate.
- Propagate trace context across Gemini MCP → gateway → REST adapter → Core facade → governed dispatcher.
- Trace metadata must never affect identity, workspace, scope, approval or capability decisions.
- Attribute allowed success, role/scope denial, unknown tool, workspace denial, approval_required, rate/quota refusal, idempotency conflict/replay, timeout/uncertain mutation and internal error.
- Audit identifiers and safe metadata only. Never log bearer tokens, OAuth codes, consent codes, signing material, raw secrets or full sensitive request bodies.
- A trace ID in a response is not proof of an exported span. Verify provider/exporter separately.

## 7. Task step schema: current wire contract versus normalized handoff

**Observed current implementation:** modules/external_api.py TaskStepIn and server.py AgentTaskStepIn accept capability and arguments only; extra fields are forbidden. modules/agent_task_engine.py TaskEngine.create stores capability and arguments. Maximum 40 steps. The exact native contract is contracts/governance/task-create-core-native.v1.schema.json.

**Canonical executor handoff:** use capability_id, arguments, optional step_id, workspace_id, approval_id and advisory metadata. This is contracts/governance/task-create-normalized.v1.schema.json. It is intentionally distinct from the currently deployed wire schema.

**Do not send the normalized object directly to /api/tasks or /v1/external/tasks.** It will be rejected because capability_id, step_id, workspace_id, approval_id and metadata are not accepted step properties. The normalized-to-native adapter is a follow-up implementation, not claimed present by this documentation change.

Required adapter algorithm before enablement:
1. Validate normalized envelope and strict step fields.
2. Resolve capability_id against live Core capability registry; unknown IDs fail closed.
3. Check authenticated principal role, scope and requested workspace against registry/workspace policy.
4. Hydrate read_only, side_effect_level, risk_class, requires_authorization, executor and permission action from Core registry. Ignore/reject caller governance claims.
5. Validate arguments against the resolved capability schema and path jail.
6. Map the registered capability to the native task-engine invocation name (capability) using registry metadata; never guess from display names.
7. Treat approval_id as a reference only if Core's approval authority validates it for exact capability, workspace, argument digest, actor, expiry and single use. Otherwise reject it. Do not add caller approval fields to current native schema.
8. Persist trace/task/step correlation and audit normalization, decision and result.

The current task engine has operator task lifecycle authorize, approve_step, run, pause, cancel and recover. Task creation creates a plan; it does not execute it. Mutating steps stop in WAITING_FOR_APPROVAL. Recovery treats interrupted mutations as uncertain and requires human review.

## 8. Verification provenance: 15 / 18 / aggregate tools

- **15 R27 tools:** historical live-capture evidence. Only call them live-captured if the original capture artifact and timestamp are present.
- **3 R28 security-audit tools:** derived from first-party stdio MCP schemas and isolated registry publication tests. Code-level/isolated until loaded by running Core and called end-to-end.
- **18 Niblit tool contract:** 15 historical R27 + 3 R28. This does not prove live Core currently exposes 18.
- **Desktop wrappers:** four separately gated desktop tools may make an aggregate gateway list 22. Do not conflate 18 Niblit tools with an aggregate 22-tool list. If Gemini must see exactly 18, provide a distinct Gemini allowlisted surface or principal-specific filtering; Core denial alone does not hide tool descriptions.
- **Live activation:** requires explicit Operator authorization, preflight, Core rebuild/restart, gateway reload and Gemini reconnect. No activation is implied by schema tests.

## 9. Deterministic handoff runbook

**Before execution:** assign one track, one executor owner and exact root/path allowlist; record HEAD/branch/status/tracked diff/untracked inventory for Git repositories; record file inventory/hashes for no-Git roots; define read-only vs mutation, acceptance tests, timeout and dependencies; check no other executor owns the same files; validate handoff JSON; ensure credentials are not required in prompts/logs/artifacts.

**During execution:** use only Core-governed capabilities for Niblit effects; keep outputs bounded and redacted; do not mutate outside assigned paths; do not silently broaden scope; if a blocker crosses tracks, emit a handoff and stop.

**After execution:** re-inventory status/diff/untracked files; report exact touched paths, commands, test counts, failures and environment limits; verify no secret leakage, unapproved effects, service restart, publish or live trade; return verification status and one next action.

## 10. Example: native read-only task proposal

This follows the current native task wire schema, not the normalized schema:

    {
      "intent": "security-audit-target-discovery",
      "objective": "List registered audit targets before a read-only scanner review.",
      "steps": [
        {
          "capability": "niblit_security_audit_list_targets",
          "arguments": {}
        }
      ]
    }

A normalized executor plan instead uses capability_id and must pass through the registry-backed adapter described above. Do not assume that adapter exists yet.

## 11. Live activation gate

No activation unless the Operator explicitly approves a change window. Preflight: verify Core and gateway process ownership; validate issuer/audience/resource and Gemini subject; confirm Gemini effective scopes are exactly niblit.read; validate gateway tool allowlist (18 or explicitly approved 22); verify MCP SDK/protocol and manifest loading; ensure audit DB and trace provider are healthy; confirm no conflicting Freebuff edits; snapshot runtime status. After activation, test success, denied mutation, approval-required, malformed schema, expired/wrong-audience token and correlated audit/trace. Abort on unexpected scope or authority.


## 12. Desktop approval implementation boundary

The inspected desktop MCP implementation uses server-defined command profiles (command_id), shell=false, a 120-second maximum command timeout, 40,000-character output cap, 32-argument cap, and a one-time approval identifier. The approval store currently binds an approval to the tool name and expiry/single-use lifecycle; it does **not** prove a binding to a canonical target path or content/argument digest. The policy JSON marks exact payload binding as a hardening requirement, not a current guarantee. Do not claim that a valid approval_id alone proves the Operator approved a specific file body or command arguments. A stronger approval authority should bind principal/actor, capability, canonical workspace/path, argument or content digest, expiry, nonce and one-time consumption, and audit the binding without logging sensitive content.


## 13. Gemini task-coordination scope mismatch

The inspected external exposure entries declare niblit_get_task as niblit.read, but niblit_create_task, niblit_pause_task and niblit_cancel_task require niblit.tasks.write. The current gemini.collaborator principal has only niblit.read. Therefore Gemini can retrieve task state but cannot create, pause or cancel tasks under the current principal. Its coordinator responsibility is presently limited to decomposition, preparing handoff payloads and read-only task tracking. Granting niblit.tasks.write would be a deliberate scope change requiring Operator approval and a separate review of task ownership/cancel semantics; it must not be inferred from this document or from a task handoff. Task proposal creation is a mutation to the task ledger even though it does not execute the proposed steps.

## 14. Verification snapshot (2026-12-01)

- Governance schema tests: 5 passed. Draft 2020-12 schema meta-validation, four example handoffs, native-vs-normalized task strictness and desktop policy invariants are covered.
- Focused OAuth, external gateway integration/surface, gateway hardening, security scanner and governance contracts: 108 passed. Four JWT test fixtures emitted PyJWT weak-HMAC-key warnings; these were test warnings, not production key inspection.
- BountyForge scanner/plugin tests: 10 passed.
- Task-engine, desktop MCP and capability-registry focused set: 26 passed when excluding one known stale desktop command-runner test. Full set: 26 passed, 1 failed. The failing test passes executable name python as the first argument; current implementation accepts server-side command profile IDs (for example python_script) and fixed profile argv, never arbitrary executable names. This is a test/contract mismatch in tests/test_mcp_desktop_tools.py, not a reason to weaken the command allowlist. It remains with the owning desktop track.
- No full Core/Cloud/Lean suite was run. No BountyForge Phase 2/3 suite was run. No live Core/gateway process, Gemini MCP session or broker action was started or changed.

## Next-stage MCP control plane

The multi-agent MCP profile, workspace-selection, GUI, resource/prompt and approval-boundary implementation record is maintained in [MCP_NEXT_STAGE.md](MCP_NEXT_STAGE.md). First-party skill packs are auto-discovered from `skills/*/SKILL.md` by `modules.agent_skill_registry`; skill text is guidance, never authorization.
