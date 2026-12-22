# 03 — Routing: from intent to one verified result

This document describes how a request becomes a path inside Core: decompose,
choose local or cloud, run, return one verifiable result. Each step names what
already exists, and what is missing.

Status: proposal for ADR-0004. It reuses modules; it does not add a new router
alongside `cognitive_router` and `brain_router`.

---

## 1. The pipeline

```
intent → decompose → select capability → choose executor → run → verify → result
  (1)       (2)            (3)                (4)           (5)     (6)      (7)
```

Every step has an owner module today. The gaps are marked **missing**.

### Step 1 — Intent

| Exists | File |
|---|---|
| Rule-based intent parse (status, memory, learn, search, terminal, research) | `modules/intent_parser.py:133` `parse_intent`, `:202` `understand_prompt` |
| Intent profiles and confidence | `modules/intent_engine.py:167` `IntentEngine` |
| Command vocabulary and suggestions | `server.py:204-240` `COMMANDS`, `_SHELL_COMMANDS`; `server.py:278` `_suggest_command` |

**Missing:** a typed intent object. Today `parse_intent` returns
`(intent: str, dict)` with free-form keys. The contract needs:

```json
{"intent_id": "...", "verb": "search|trade|learn|observe|answer|operate",
 "object": {"kind": "memory|market|file|desktop|model", "ref": "..."},
 "constraints": {"live": false, "budget": {"model_calls": 1}},
 "confidence": 0.0, "raw": "user text"}
```

### Step 2 — Decompose

| Exists | File |
|---|---|
| Deliberative planning with risk scores per action | `modules/deliberative_planner.py:88` |
| Multi-step execution graph with typed steps | `modules/execution_graph.py:119` `ExecutionGraph`, `:70` `StepResult` |
| Task planning for durable work | `modules/agent_task_engine.py`, `modules/task_admission.py:52` |

**Missing:** a decomposition that is a list of typed capability calls from
`01-IPC-CONTRACT.md`, not free-form steps. Today `ExecutionGraph` steps are
Python callables. They must become `{method, params}` pairs so the same plan can
run in-process or be audited before it runs.

### Step 3 — Select capability

| Exists | File |
|---|---|
| Capability registry with audit and execution records | `modules/capability_registry.py:171` |
| Tool catalog and command surface audit | `server.py:1597` `/api/agent/tools`, `modules/command_surface_audit.py` |
| Governed external capability facade | `modules/external_capability_facade.py` |

**Missing:** the registry does not say which executor can serve a capability
(local model, cloud model, Lean, MT5, desktop) or what its guardrails are. Each
capability needs three fields: `executors[]`, `approval: none|operator`,
`guardrails[]` (keys from `02-STATE-MACHINE.md` §6).

### Step 4 — Choose executor (local or cloud)

| Exists | File |
|---|---|
| Model selection by role | `modules/model_orchestrator.py` (descriptors, GGUF checks) |
| Cognitive routing by mode | `modules/cognitive_router.py:140` |
| Brain routing by prompt analysis | `modules/brain_router.py:71` |
| Fallback chain and health | `server.py:4630` `/v1/runtime/fallback`, `modules/docker_backend.py` |
| Local model edge | 8766/8773-8775 llama.cpp; 8797 MCP edge |
| Cloud inference | 8791 |

**Missing:** one decision function with inputs it can actually read. It is
missing because no module today combines capability, health, load and policy in
one place. Proposed:

```python
def choose(capability, intent) -> Executor
# inputs
#   capability.executors                  # from step 3
#   health(executor).state                # kernel.health, not a fresh probe per call
#   load(executor).queue_depth, p95_ms    # from the module's own metrics
#   intent.constraints.live               # live work never routes to cloud
#   policy.runtime_mode                   # normal | cautious | survival | lockdown
# rules, first match wins
#   1. if capability.requires_local        -> local only
#   2. if intent.constraints.live          -> local only (Core-owned path)
#   3. if runtime_mode == lockdown         -> refuse new execution
#   4. drop executors whose health != active
#   5. drop executors whose p95_ms > intent.deadline_ms
#   6. prefer local when quality_estimate >= cloud_estimate - tolerance
#   7. otherwise cloud, if healthy
#   8. none left -> dependency_unavailable (no silent fallback to a worse path)
```

The quality estimate is the honest problem. There is no measured
local-vs-cloud quality score today. Start with a static per-capability
preference in the registry, record every choice and its outcome in the trace,
and let measured outcomes replace the static value later. Do not pretend to a
score that does not exist.

### Step 5 — Run

| Exists | File |
|---|---|
| Governed tool loop | `modules/llm_tool_loop.py` |
| Command execution with validation | `modules/core_tool_runtime.py:1611` comment; `server.py:4102` |
| Trading desk | `modules/venue_desk.py`, `modules/core_trading_sessions.py` |
| Demo autotrader worker | `modules/demo_autotrader.py` |
| Memory laboratory gateway | `modules/memory_laboratory/runtime.py` |

Each run is one `action` in the state machine, with an idempotency key and a
deadline.

### Step 6 — Verify

| Exists | File |
|---|---|
| Admission ownership and ambiguity handling | `modules/task_admission.py:32-58` |
| Trace propagation | `modules/telemetry.py` |
| Verification blocks in review/council paths | `server.py:4590` `GuffReviewBody.verification_result` |
| Broker position verification after send | `modules/venue_desk.py:607-615` (`position_verified`) |

**Missing:** a single verification verdict for every action, not only trading
and code review. The result must answer: did the effect happen, and can it be
proved from a source outside the worker that claims it?

### Route ownership

Who owns each step today, and who owns it after the migration. A step is not
"moved" until its owner column names the new module.

| Step | Owner today | File | Owner after | Phase |
|---|---|---|---|---|
| 1 Intent | `intent_parser` / `intent_engine` | `modules/intent_parser.py:133`, `modules/intent_engine.py:167` | same modules, typed `Intent` object | P2 |
| 2 Decompose | `deliberative_planner`, `execution_graph` | `modules/deliberative_planner.py:88`, `modules/execution_graph.py:119` | same modules, steps become `{method, params}` | P2 |
| 3 Capability | `capability_registry` | `modules/capability_registry.py:171` | same registry, executor metadata added | P2 |
| 4 Choose | **none** (implicit per path) | `modules/cognitive_router.py:140`, `modules/brain_router.py:71`, `modules/model_orchestrator.py` | `kernel/routing.py` `choose()` | P2 |
| 5 Run | `llm_tool_loop`, `core_tool_runtime`, `venue_desk` | `modules/llm_tool_loop.py`, `modules/core_tool_runtime.py:1611`, `modules/venue_desk.py` | same modules, called through IPC | P1-P4 |
| 6 Verify | `task_admission`, `telemetry` | `modules/task_admission.py:52`, `modules/telemetry.py` | same, plus one verdict per action | P2/P4 |
| 7 Result | each route shapes its own JSON | `server.py` (265 paths) | one envelope from `kernel/result.py` | P2 |
| Memory front door | three implementations | `server.py:3193`, `modules/external_api.py:462`, `modules/native_llm_api.py:446` | one `memory.search` in the kernel | P1 |

The memory row is the measured defect from `00-AUDIT.md` F5: the Core route
answered 503 while the desk was healthy. P1 proves the replacement on that one
call.

### Step 7 — Result

One envelope, always the same shape:

```json
{
  "result_id": "...",
  "trace_id": "9a1e...",
  "ok": true,
  "answer": {"text": "...", "kind": "answer|action|observation"},
  "evidence": [{"source": "lean|memory|broker|file|model", "ref": "...",
                "digest": "sha256:..."}],
  "verification": {"result": "pass|fail|unverified", "checks": [], "by": "..."},
  "executor": {"module": "cloud.inference", "model_id": "...", "local": false},
  "guardrails": {"approvals_used": [], "refusals": []},
  "cost": {"model_calls": 1, "wall_ms": 0}
}
```

`verification.result` may be `unverified`. That is a valid answer and must not
be dressed up as `pass`. This matches the existing rule in the desktop
architecture doc: failed checks stay visible.

---

## 2. What is missing, in one list

1. A typed `Intent` object (step 1).
2. Plans as `{method, params}` pairs (step 2).
3. Executor and guardrail metadata on each capability (step 3).
4. One `choose()` function with a recorded decision (step 4).
5. A measured local-vs-cloud quality signal (step 4).
6. A verification verdict for non-trading actions (step 6).
7. One result envelope returned to UI, mobile, MCP and CLI (step 7).

Items 1-4 and 7 are code-shaped and can be added as wrappers. Item 5 is data:
it needs outcomes recorded for a while before it can be trusted.

---

## 3. What already works and must be kept

- The eight-layer, one-way baseline. Routing sits in L2/L4/L6 and calls L8 for
  verdicts. L8 never calls upward.
- `capability_registry` audit rows. The router writes through it; it does not
  add a second audit.
- `task_admission` single-owner rule. The router must not run two copies of one
  plan.
- `venue_desk` revalidation. The router may choose the path; it may not skip a
  precondition inside it.

---

## 4. Worked example: "buy 0.01 EURUSD on demo"

| Step | Today | After |
|---|---|---|
| 1 Intent | `parse_intent` → `("trade", {...})` (free-form) | `verb: trade`, `object: market`, `constraints.live: false` |
| 2 Decompose | planner steps as callables | `[venue.account, venue.intent.propose]` |
| 3 Capability | registry entry, no executor list | `executors: [mt5.demo]`, `approval: operator` |
| 4 Choose | implicit (`venue_desk` calls MT5 directly) | `choose()` → `mt5.demo`; cloud excluded because the intent is an action |
| 5 Run | `POST /api/venues/mt5/intents` | `venue.intent.propose` over IPC |
| 6 Verify | `plan_hash` returned | same, plus `verification: pending_approval` |
| 7 Result | route-shaped JSON | result envelope with `verification.result: unverified`, reason `approval_pending` |

Then the human approves, `venue.intent.execute` runs, and step 6 re-runs with
`position_verified`.

---

## 5. Tests that cover this today

| Test | Covers |
|---|---|
| `test_niblit_router.py` | intent routing |
| `tests/test_execution_venue_router.py` | venue selection |
| `tests/test_joint_trading_safety.py` | end-to-end trading safety |
| `tests/test_chat_router.py` | chat path selection |
| `tests/test_llm_tool_contract.py` | tool loop contract |

Gaps: no test asserts a single result envelope, and no test asserts the
`choose()` decision. Both come with P2 and P3.
