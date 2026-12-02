# R27 — Test and Acceptance Matrix

Evidence root: `D:/NiblitAIOS/r27-evidence` (new directory, prior evidence untouched).
Live artifact: `live/live-external-20261129-140954.json`.

## Automated tests

| Suite | Command | Result |
|---|---|---|
| R27 acceptance | `PYTHONPATH=. C:/Python314/python.exe -m pytest tests/test_external_integration_r27.py -q --basetemp=D:/NiblitAIOS/r27-evidence/tmp3` | **50 passed**, exit 0 → `pytest-external.txt` |
| Regression subset | `PYTHONPATH=. … pytest tests/test_capability_registry_r23.py tests/test_llm_tool_loop.py tests/test_agent_task_engine.py tests/test_core_telemetry.py tests/test_lean_analysis_capability.py tests/test_mcp_agent_bridge.py -q --basetemp=…/tmp4` | **74 passed**, exit 0 → `pytest-regression.txt` |

`--basetemp` is required: pytest's default Windows temp directory raises
`WinError 5` on this machine.

### What the 50 acceptance tests cover

Identity (issuer, audience, signature, expiry, lifetime cap, unknown/disabled
principal, opaque token, scope intersection, empty-scope denial, fail-closed
`identity_not_configured`); policy (declared vs live reconciliation, missing
command, side-effect drift, `policy_mismatch`); authorization (role, scope,
approval, workspace narrowing, unknown tool, tool→capability resolution); schemas
(closed input, unknown argument rejection, identity fields not accepted); transport
(problem+json status/code, request id echo, body limit, origin, rate limit);
idempotency (same key same body replays, different body conflicts); tasks (create,
owner-only control, operator-only authorize/run, step must be an exposed
capability, invalid state → 409); MCP (tool registration, schema presence, refusal
mapping to `isError`, unauthenticated 401 with resource metadata, stdio token
requirement, method restriction); audit persistence; OpenAPI 3.1 export.

## Live evidence (running runtime, real credentials)

| Check | Result |
|---|---|
| REST `/health`, `/capabilities`, `/workspaces`, `/security/status` | 200 |
| `system_status` | 200, `ok: true`, `capability_id: niblit.system.status` |
| `inspect_repository` / `list_repositories` | 200, real repository data |
| `memory_search` | 200 |
| market analysis via REST | 200, `bars_used: 120`, `dataset_sha256: 499d927f1bb7…`, `feature_sha256: 83a00d7652ae…`, 5 algorithm versions, `authority: evidence_only` |
| Task create → replay with same key | 201 / 201 `idempotent_replay: true` |
| Run before authorise | 409 `invalid_task_state` |
| Run by engineering agent | 403 (operator-only) |
| Authorise + run by operator | 200 → task `COMPLETED`, step `run_lean_analysis` complete |
| Engineering change as engineering operator | 409 `approval_required` |
| Engineering change as operator | 200 |
| Research search as engineering operator | 409 `approval_required` |
| Agent approving its own task | 403 `role_not_permitted` |
| Operator authorise gate task | 200, `PLANNED → AUTHORIZED` (plan not executed) |
| MCP initialize / tools | protocol `2025-11-25`, 15 tools |
| MCP calls (engineering): system_status, list_repositories, inspect_repository, analyse_market | 4/4 success (`isError: false`) |
| MCP inspect as ordinary agent | refused (`isError: true`, `role_not_permitted`) |
| Unauthenticated MCP | 401 with `oauth-protected-resource` |
| Registry export view | 15 tools, all `executable` |
| Tool-surface agreement (config ↔ Core metadata ↔ gateway ↔ OpenAPI) | 4 tests, `test_external_tool_surface_r27.py` |
| Audit | `external.invoke` rows in `capability_registry.audit_events` with request id, trace id, workspace, role, outcome |

Denial matrix (11 live denials): no credential, malformed credential, wrong
audience, expired, unknown principal, role_not_permitted, workspace_not_permitted,
unknown tool, identity fields injected in body (422), foreign Origin, unknown route.

## Not covered / limitations

* **MCP Inspector GUI** was not used. Protocol behaviour was verified with the
  official Python SDK client (initialize, tools/list, tools/call) — a real session,
  but not an Inspector session. Inspector steps are documented for the operator.
* **ChatGPT** was not connected: no public ingress and no OAuth authorization
  server. See `docs/R27_CHATGPT_CONNECTION_GUIDE.md`.
* **Freebuff's own MCP client configuration** was not established. What was proven
  is that the Freebuff execution environment made real authenticated REST and MCP
  calls to the running runtime.
* **Cross-process trace receipt (B15)** is not proven. `trace_id` is present on
  every result and audit row and propagated through the existing telemetry module,
  but no OTLP collector export was observed and confirmed end to end.
* **No concurrent-load or fuzzing test.** Rate limiting and body limits are
  unit-tested, not load-tested.
* Pre-existing, unrelated failures left untouched: `tests/test_control_api.py`
  health-probe assumptions (Lean is actually live) and
  `tests/test_command_runtime.py` (asserts 47 governed commands; live runtime has
  132).
