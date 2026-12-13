# Layer 8 — Governance, Security & Observability
## Initial repository audit and implementation status — 2026-12-08

### Status vocabulary

This document records the first source-grounded implementation increment. A class,
contract or isolated passing test is not evidence that the whole runtime is
enforced. Runtime integration and live acceptance remain separate gates.

## 1. Implemented in this increment

### 1.1 Versioned policy data

Added `contracts/governance/layer8-policy.v1.json`.

- Default effect is deny.
- Unknown actions are denied.
- `secrets.read` and the `secrets.*` family are denied.
- `trading.live.dispatch` is explicitly denied until the complete live-trading
  authority, risk caps and independent kill switch are integrated and tested.
- Paper dispatch requires a Core-resolved `niblit.trading.paper` scope and a
  Core-resolved paper trading mode; caller context cannot switch the mode.
- Filesystem reads and writes are constrained to Core-resolved workspace roots.
- Deletes and shell execution require a trusted approval consumer and a
  human-approver identity. Shell execution additionally requires a server-side
  command-id allowlist.
- Gemini collaborator denials are explicit for generic filesystem mutation,
  delete and shell execution.

The policy is JSON data, versioned in the repository. It is not yet an OPA/Rego
sidecar and no new policy service is introduced.

### 1.2 In-process policy decision point

Added `modules/policy_decision_point.py`.

- Loads and validates both the Layer 8 policy and existing
  `desktop-tool-policy.v1.json`.
- Fails closed if either policy is missing, malformed or not marked fail-closed.
- Requires a trace id and a Core-injected principal resolver.
- Ignores caller-supplied role/scope claims; effective scopes are the
  intersection of Core-resolved scopes and policy-authorized scopes.
- Enforces path containment after canonical resolution, parent-segment
  rejection, protected path components, size/time/output/argument limits and
  server-side command-id allowlists.
- Uses an injected approval consumer. No consumer is installed by default:
  approval-required actions remain denied until a trusted adapter can return
  evidence of the human approver.
- Emits redacted decision receipts through Core's capability/audit registry by
  default. If audit admission fails, an otherwise allowed decision becomes a
  denial.
- Returns explicit obligations, including `require_approval`, `audit` and
  `redact`.

The PDP does not execute tools. The current working tree now invokes it from
both `LlmToolLoop.invoke` (direct Command dispatch) and the LLM chat tool-call
loop before the registered handler is called. The production singleton enables
this hook. The hook fails closed if policy evaluation raises or returns a deny.
A real-PDP integration test now exercises an allowed in-workspace write and a
denied outside-workspace write through `LlmToolLoop.invoke`, asserting that the
handler receives only the allowed call. This establishes enforcement at those
two loop entry points; it does not establish coverage of every side-effecting
MCP, task, desktop, or trading route.

### 1.3 Decision matrix and regression tests

Added `tests/test_policy_decision_point.py`.

The generated matrix is 5 subjects × 15 actions × 5 resource classes = **375
decisions**. Additional tests cover:

- unknown tool denial and malformed policy/context;
- caller role/scope spoofing;
- Gemini collaborator denials;
- path traversal, outside-workspace and protected-path rejection;
- missing trace id and audit failure;
- approval target binding and required human-approver evidence;
- missing approval adapter and wrong approver;
- paper-scope and paper-mode enforcement;
- live trading denial;
- command-id allowlisting and resource limits;
- redaction of raw arguments and resource paths from audit receipts.

### 1.4 Legacy unknown-tool fallback removed

Updated `modules/niblit_tool_executor.py`: an unregistered tool name no longer
gets converted into an arbitrary `niblit_exec` command. It returns the typed
`unlisted_tool_denied` refusal.

Updated the regression in `test_local_brain.py` to assert that the fallback
executor is never called.

### 1.5 Cross-layer doctrine recorded

Appended the architecture index invariants to `AGENTS.md`: one trace id,
prompt assembler, governed executor, memory API, API schema, approval authority,
default-deny policy and paper-first trading posture. The text explicitly says
that normative requirements do not certify current runtime enforcement.

## 2. Existing components confirmed in source

| Existing component | What source currently demonstrates | Layer 8 interpretation |
|---|---|---|
| `modules/approval_authority.py` | Core SQLite records bind principal, tool, workspace root and canonical action digest; the human decision stores `approved_by`, `approver_role`, `channel` and time; consumption is single-use | Strong Core authority foundation; authenticated approval-surface convergence remains to be proven |
| `modules/governance_durable_adapter.py` | Optional durable mirror with append-only hash-chained receipts; Core consumption precedes mirror consumption | Supplemental operator-governance ledger, not a replacement authority |
| `modules/governance_core_integration.py` | Trusted Core operator-UI command/task-control paths can issue and consume Core approvals; trading-risk commands are refused | Narrow operator path; not all agent/MCP execution |
| `modules/policy_lifecycle.py` | SQLite policy state machine with version/revision, legal transitions, approval separation and append-only history | Trading policy lifecycle, not a general PDP |
| `modules/event_sourcing.py` | JSONL event append and in-memory event list; persistence errors are logged and swallowed, and startup reads only log event types rather than rebuilding the event list | Useful prototype, not a reliable tamper-evident audit ledger |
| `modules/capability_registry.py` | SQLite execution records and an `audit_events` insert path shared by Core capability decisions | Canonical Core audit foundation; no hash chain/cold export was established in this inspection |
| `modules/agent_tool_approval.py` | Process-local pending queue, TTL and one-time consume; approval endpoint replays the exact stored tool arguments under a context-local permission grant | Human approval UX exists, but the queue is not a durable Core action-approval record |
| `modules/permission_manager.py` | File-backed persistent permission flags plus context-local one-time grants | Existing permission gate; not equivalent to argument-bound approval |
| `modules/llm_tool_loop.py` | Registered schemas, schema validation, permission checks and pre-handler PDP calls from production `invoke` and chat dispatch | Main governed tool-loop boundary; complete cross-surface coverage remains unverified |
| `modules/mcp_desktop_tools.py` | Core approval consumption and audit-admission checks before MCP desktop side effects | Separate governed path that must converge on the same PDP/executor contract |
| `modules/rate_limiting.py` | Global and per-endpoint token buckets | Does not yet implement the requested per-subject/per-action/model-spend quotas |
| `modules/circuit_breaker.py` | Generic closed/open/half-open circuit breaker | Useful resilience primitive; not an SLO/error-budget system |
| `modules/monitoring_alerting.py` | In-memory `AlertManager` with threshold callbacks and in-memory history | Not a burn-rate/SLO alerting pipeline or durable incident record |
| `modules/telemetry.py` / `metrics_observability.py` | W3C/OpenTelemetry propagation/export is supported but disabled without exporter/capture configuration; the legacy collector stores metrics/traces in memory | Useful tracing foundation; production export, capability SLOs and dashboards are not established |

## 3. Confirmed integration gaps

1. **PDP dispatch coverage:** the production `LlmToolLoop` now calls the PDP
   before direct `invoke` and chat tool dispatch; `execute_governed_command`
   reaches the same `invoke` boundary. This is tested at the loop boundary.
   The separate MCP desktop implementation still has its own approval and
   audit checks, and its approval-binding contract has not yet been proven to
   converge with the PDP's Core approval consumption. Other side-effect routes
   require explicit cross-path acceptance before global enforcement is claimed.
2. **Human approval convergence:** the Core approval authority now stores and
   returns `approved_by`, `approver_role`, `channel`, approval time and the
   action digest, and validates the operator role/channel before recording the
   decision. The remaining gap is proving that the authenticated desktop/phone
   approval surfaces and every agent/MCP approval request issue and consume
   this same Core record rather than a parallel process-local grant.
3. **Agent approval queue:** `agent_tool_approval` keeps pending requests in a
   process-local dictionary. It stores the tool and arguments and replays them
   once after trusted-origin approval, but it does not issue a Core digest-bound
   approval record with a durable approver identity.
4. **Principal resolver:** the current dispatch hook injects a resolver
   closure over Core's `command_scope` principal context. The server chat path
   builds that context from its local operator / agent identity resolver, while
   the external facade copies fields from the verified `external_identity`
   `Principal`. The PDP does not accept role/scope claims from tool arguments.
   Remaining work is to audit every dispatch entry point for equivalent trusted
   context injection and prove workspace/command resolution for each.
5. **Audit completeness and integrity:** the Core capability registry writes
   SQLite audit rows, but the inspected table path is not hash-chained and has
   no cold-export evidence. The older `EventStore` is not reliable enough to
   substitute: it swallows persistence errors and does not reconstruct loaded
   events. The optional durable adapter has a hash chain, but it is opt-in and
   scoped to operator workflows. One mandatory Layer 8 audit contract is not
   yet proven across every side effect.
6. **Secrets/redaction:** protected path checks exist in several tools and this
   PDP hashes its resource reference and arguments. A full-session redaction
   guarantee across every log, trace, artifact and exception sink is not yet
   proven.
7. **Rate limits:** current token buckets are global/per-endpoint. Per-subject,
   per-action-class, desktop-action and model-spend budgets remain to be built
   and integrated.
8. **SLOs/incident response:** the inspected `AlertManager` is in-memory
   threshold alerting; the legacy metrics collector is also in-memory, while
   OpenTelemetry export is opt-in. The four required capability dashboards,
   burn-rate alerts, trace-linked alerts, incident runbooks and quarterly
   drill evidence remain unverified.
9. **Trading:** the operator governance seam explicitly refuses trading-risk
   commands and reports paper as default. Live dispatch must remain denied
   until per-order caps, daily loss caps, broker credential isolation and an
   independent kill switch have verified acceptance evidence.

## 4. Verification evidence

The focused acceptance batch completed with **456 passed, 3 warnings in
61.99 seconds (exit code 0)**. It covered:

- `tests/test_policy_decision_point.py` (including all 375 matrix decisions)
- `tests/test_approval_authority.py`
- `tests/test_policy_lifecycle.py`
- `tests/test_agent_tool_approval.py`
- `tests/test_governance_core_integration.py`
- `tests/test_governance_durable_adapter.py`
- `tests/test_core_tool_runtime.py`
- `test_niblit_dev_agent_phase3.py`
- the targeted legacy unknown-tool denial test in `test_local_brain.py`

The three warnings were upstream Binance/websockets deprecation warnings; no
test failed in this acceptance batch.

A broader batch that included all of `test_local_brain.py` produced two
failures outside the Layer 8 changes:

- `test_ask_forwards_supplied_system_prompt_to_cloud_runtime`: the current
  LocalBrain path adds the deterministic native-cognition hint system message.
- `test_gateway_owns_runtime_status_not_inference_routing`: the current
  LocalBrainGateway still exposes `route_inference`.

These are recorded as existing baseline failures, not attributed to this
increment and not modified as part of Layer 8.

Follow-up acceptance on 2026-12-08:

- The focused policy / dispatch / LLM-loop batch completed with exit code 0.
- A new real-PDP test exercised `LlmToolLoop.invoke`: an in-workspace write
  passed, an outside-workspace write was denied, and the handler observed only
  the allowed call.
- A nine-file cross-path batch completed with exit code 0 in 49.85 seconds.
  It covered the PDP, Layer 8 dispatch integration, LLM tool loop, Core tool
  runtime, external tool surface, agent approvals, MCP desktop tools, task
  approval and Core governance integration.
- That cross-path run exposed an MCP desktop live-control/overlay audit-call
  signature mismatch and a missing approval helper. The production path now
  uses the existing Core approval consumer with workspace/action binding and
  the canonical audit-admission signature. The two affected focused tests and
  the full nine-file batch pass after the correction.
- The MCP desktop approval contract is still not certified as a single PDP
  approval path: its binding normalization and interaction with the loop-level
  PDP need a dedicated end-to-end test before that route is accepted.

No Core/Cloud/Lean/UI service was restarted. No secret, environment file,
broker configuration or production approval database was modified. Existing
dirty worktrees were preserved.

## 5. Next implementation order

1. Finish the Core principal-resolver contract and enumerate every registered
   side-effecting capability against the PDP. Verify all chat, Command, MCP,
   desktop, task, ALE and trading paths converge on the same decision and
   approval contract; resolve the MCP desktop approval-binding mismatch before
   treating that route as accepted.
2. Extend the Core approval lifecycle to carry trusted `approved_by`,
   `channel`, subject identity and exact action binding from the actual
   authenticated desktop/phone approval path. Migrate the process-local agent
   approval queue without introducing a second authority.
3. Route MCP desktop, workspace, shell, task, ALE and trading side effects
   through the same PDP and executor contract; add cross-path bypass tests.
4. Implement subject/action/model-spend rate budgets and typed refusal
   receipts.
5. Apply a shared redaction filter to all structured log, trace, audit and
   artifact sinks; run the planted-secret full-session test.
6. Complete SLO instrumentation, dashboards, burn-rate alerting, runbooks and
   containment drills.
7. Keep live trading denied until the trading-specific Layer 8 acceptance
   gates pass independently.

## 6. Change boundary

This is a source-level increment only. The new PDP is not activated in the
running Core process. Do not report the Layer 8 veto as globally enforced until
the integration and cross-path acceptance gates above pass.
