# 01 — Internal IPC contract

This document defines the typed call contract that replaces loopback HTTP calls
between sub-modules. External callers keep HTTP. Internal callers use this
contract, with or without a socket.

Status: proposal for ADR-0002. No code is written until each call below has a
schema and an owner.

---

## 1. Why a contract and not a port

Today the same question ("who is calling, for what, under which approval") is
answered four ways:

| Edge | Today's proof | Where |
|---|---|---|
| Core → MT5 | peer PID + process image | `services/mt5_adapter/app.py:659-681` |
| Core → Cloud | shared service token | `niblit-cloud-server/app/main.py:32-56` |
| Core → Lean | optional bearer, empty in config | `niblit_lean_algos/analysis/api.py:10,28,49` |
| Remote → Core | OAuth/JWT | `modules/external_identity.py` |

One envelope makes those four cases one case with a `credential_class` field.
It also gives L8 a single interception point: every call crosses one dispatcher,
so policy can be applied once.

---

## 2. Envelope

Every request is one JSON object with these fields. All are required unless
marked optional.

```json
{
  "envelope_version": "niblit.ipc/1",
  "request_id": "0f3c...  (uuid4, unique per attempt)",
  "trace_id": "9a1e...    (32 hex, W3C compatible)",
  "span_id": "4b2c...     (16 hex)",
  "parent_span_id": "optional",
  "deadline_ms": 30000,
  "idempotency_key": "sha256:...",
  "caller": {
    "principal_id": "desktop_operator",
    "credential_class": "process",
    "process": {"pid": 19180, "image": "C:\\Python314\\python.exe", "boot_id": "..."},
    "workspace_root": "D:/NiblitAIOS/repositories/Niblit",
    "layer": "L7"
  },
  "approval": {
    "approval_id": "niblit-apr-...",
    "action_digest": "sha256:..."
  },
  "method": "memory.search",
  "params": {}
}
```

Rules:

| Field | Rule |
|---|---|
| `envelope_version` | `niblit.ipc/MAJOR`. Server accepts the same major and a minor less than or equal to its own. Never negotiate silently. |
| `request_id` | Unique per attempt. A retry is a new `request_id` with the same `idempotency_key`. |
| `trace_id` / `span_id` | Continue the caller's trace. `modules/telemetry.py` already propagates `traceparent`; reuse it. |
| `deadline_ms` | Absolute budget from send to answer. Server must refuse work it cannot finish, not run past the deadline. |
| `idempotency_key` | Required for every method that changes state. The server stores the key with the result digest and replays the stored result on a duplicate. |
| `caller.credential_class` | One of `process`, `operator`, `external`, `internal`. It selects the verification path; it is not a claim. |
| `caller.process` | Required for `process`. Used with the transport peer check (§5). |
| `approval` | Required only when the method's schema says so. It carries the id and the digest the approval was bound to (`modules/approval_authority.py:36-57`). |

`approval` is not authorization by itself. The server recomputes
`canonical_action_digest(principal_id, tool_name, workspace_root, action)` from
`params` and refuses on mismatch. This is the behaviour LAN already has at
`modules/approval_authority.py:367-430`; the envelope only carries it.

---

## 3. Response

```json
{
  "envelope_version": "niblit.ipc/1",
  "request_id": "same as request",
  "trace_id": "same as request",
  "status": "ok",
  "result": {},
  "error": null,
  "served_by": {"module": "memory.laboratory", "version": "1", "pid": 19180},
  "elapsed_ms": 12
}
```

Error form:

```json
{
  "envelope_version": "niblit.ipc/1",
  "request_id": "same as request",
  "trace_id": "same as request",
  "status": "error",
  "result": null,
  "error": {
    "code": "approval_digest_mismatch",
    "message": "Approval is bound to a different action",
    "retryable": false,
    "detail": {"field": "volume"}
  },
  "served_by": {"module": "venue.desk", "version": "1", "pid": 19180},
  "elapsed_ms": 3
}
```

### Error codes (stable, never renumbered)

| Code | Meaning | Retryable |
|---|---|---|
| `unsupported_envelope_version` | Major version mismatch | No |
| `unauthenticated` | Transport or credential check failed | No |
| `unauthorized_scope` | Authenticated, not allowed | No |
| `approval_required` | Method needs an approval reference | No |
| `approval_unavailable` | Unknown or expired id | No |
| `approval_digest_mismatch` | Bound to different arguments | No |
| `approval_not_approved` / `approval_denied` | Human has not said yes / said no | No |
| `approval_replayed` | Already consumed | No |
| `validation_failed` | Schema or value check failed | No |
| `not_found` | Addressed entity does not exist | No |
| `conflict_state` | Entity is in the wrong state for this call | No |
| `dependency_unavailable` | A needed module is degraded | Yes |
| `deadline_exceeded` | Work did not finish in budget | Yes |
| `rate_limited` | Load guard refused | Yes |
| `internal` | Bug; carries a trace id only | Yes, once |

The codes mirror the strings the code already raises, so migration does not
change meaning: `approval_digest_mismatch`, `approval_replayed`,
`already_consumed` (`modules/executor_api.py:221-226`), `adapter_unreachable`,
`terminal_unattached` (`modules/venue_desk.py:100-120`).

---

## 4. Method schemas

Each entry gives: purpose, params, result, approval, and the code it wraps. The
"wraps" column is a promise: the new call must return what the old call
returned, or the migration is a rewrite.

### 4.1 `kernel.health`

```json
params:  {"detail": "full|summary"}
result:  {
  "runtime": {"state": "ready|degraded|stopped"},
  "modules": [{"id": "cloud.inference", "state": "active", "since": 0.0,
               "listen": null, "last_error": null}],
  "guardrails": {"emergency_stop": false, "live_enabled": false,
                 "daily_order_count": 0, "open_live_positions": 0}
}
approval: none
wraps:   GET /health (server.py:2143), /control/overview
```

### 4.2 `infer.chat`

```json
params: {
  "model_id": "qwen2.5-coder-3b",
  "messages": [{"role": "user", "content": "..."}],
  "max_tokens": 256,
  "temperature": 0.2,
  "workspace_id": "chat",
  "stream": false
}
result: {
  "text": "...",
  "model_id": "qwen2.5-coder-3b",
  "backend": "llama_server|openai|local",
  "usage": {"prompt_tokens": 0, "completion_tokens": 0},
  "finish_reason": "stop"
}
approval: none
wraps:   POST /v1/inference/chat, POST /v1/chat/completions
```

### 4.3 `lean.analyze`

```json
params: {"symbol": "EURUSD", "timeframe": "M15", "bars": 200,
         "requested": ["features", "signals"]}
result: {"contract": "niblit.lean-analysis/1",
         "features": {}, "signals": [{"rule": "...", "direction": "BUY",
                                       "confidence": 0.0}],
         "computed_at": 0.0, "degraded": false}
approval: none
wraps:   POST to 8792 (modules/control_api.py:55,
         modules/evaluation_jobs.py:105)
```

### 4.4 `memory.search`

```json
params: {"query": "...", "limit": 5, "category": null,
         "namespace": "desktop", "principal": "desktop_operator"}
result: {"records": [{"id": "...", "text": "...", "score": 0.0,
                      "category": "...", "lifecycle": "hot"}],
         "total": 0, "framework": "memory_laboratory"}
approval: none; requires `read` permission
wraps:   POST /api/memory/search (server.py:3193),
         /memory/search (modules/memory_intel/api.py)
```

This is the P1 slice. It is small, read-only, and already has a failing
observable (503) to prove the new path against.

### 4.5 `memory.upsert`

```json
params: {"records": [{"id": "optional", "text": "...", "category": "...",
                      "namespace": "desktop", "principal": "desktop_operator"}],
         "source": {"kind": "chat|research|observation", "ref": "..."}}
result: {"admitted": 0, "rejected": [{"index": 0, "reason": "..."}]}
approval: none; requires `write` permission
wraps:   POST /api/v1/memory/upsert, /memory/records
```

### 4.6 `venue.account`

```json
params: {"venue": "mt5"}
result: {"classification": "DEMO", "account": "...", "currency": "USD",
         "balance": 0.0, "equity": 0.0, "terminal_connected": true}
approval: none
wraps:   GET /api/venues/mt5/account (modules/venue_desk.py)
```

### 4.7 `venue.positions`

```json
params: {"venue": "mt5"}
result: {"positions": [{"ticket": 0, "symbol": "...", "volume": 0.01,
                        "profit": 0.0, "magic": 0}]}
approval: none
wraps:   GET /api/venues/mt5/positions
```

### 4.8 `venue.intent.propose`

```json
params: {"venue": "mt5", "symbol": "EURUSD", "side": "BUY",
         "volume": 0.01, "stop_distance": 0.0010,
         "take_profit_distance": 0.0020}
result: {"intent_id": "...", "state": "AWAITING_APPROVAL",
         "plan_hash": "sha256:...", "plan": {},
         "expires_at": 0.0, "approval_required": true}
approval: none (this call creates the thing that needs approval)
wraps:   POST /api/venues/mt5/intents (modules/venue_desk.py:459-482)
```

### 4.9 `venue.intent.execute`

```json
params: {"intent_id": "...", "plan_hash": "sha256:...",
         "operator": "riyaad", "volume": 0.01, "sl": 0.0, "tp": 0.0}
result: {"intent_id": "...", "state": "BROKER_ACCEPTED|REJECTED",
         "execution": {"retcode": 0, "order_ticket": 0,
                       "position_verified": true}}
approval: required. `action_digest` must equal the stored `plan_hash`.
wraps:   POST /api/venues/mt5/intents/{id}/execute
         (modules/venue_desk.py:540-620)
```

### 4.10 `desktop.execute`

```json
params: {"action": "click|type|key|screenshot|list_windows",
         "target": {...}, "workspace_root": "..."}
result: {"ok": true, "output": {}, "audit_id": "..."}
approval: required (digest-bound, one use)
wraps:   POST /desktop-commander/execute, POST /control/... actions
```

### 4.11 `command.execute`

```json
params: {"command": "...", "arguments": {}, "workspace_id": "chat",
         "operator": "riyaad"}
result: {"ok": true, "output": "...", "capability": "...",
         "verification": {"result": "pass|fail", "checks": []}}
approval: required only for capabilities marked `operator_only`
wraps:   POST /api/commands/execute (server.py:4102)
```

### 4.12 `task.admit`

```json
params: {"owner": "ale|research|learning", "goal": "...",
         "budget": {"model_calls": 1, "wall_seconds": 240}}
result: {"admission_id": "...", "state": "granted|busy|held",
         "expires_at": 0.0}
approval: none; admission is the gate, not a permission
wraps:   modules/task_admission.py `TaskAuthority` (line 52)
```

### 4.13 `approval.issue` / `approval.consume`

```json
issue params:  {"principal_id": "...", "tool_name": "...",
                "workspace_root": "...", "action": {}, "ttl_seconds": 600}
issue result:  {"approval_id": "niblit-apr-...", "action_digest": "sha256:...",
                "expires_at": 0.0, "single_use": true}

consume params: {"approval_id": "...", "principal_id": "...",
                 "tool_name": "...", "workspace_root": "...", "action": {}}
consume result: {"consumed": true, "approved_by": "...", "channel": "desktop"}
approval: none (this is the approval service)
wraps:   modules/approval_authority.py:131, 180, 367
```

`issue` never implies a human said yes. `approve` is a separate operator call
and stays outside the IPC surface used by modules — only the operator UI and
the phone channel may call it (`modules/approval_authority.py:180-200`).

---

## 5. Transport on Windows

### Decision

Primary transport is a **named pipe**: `\\.\pipe\niblit-core`.

Reasons:

- No listening TCP port. The end state must not add ports, and removing seven
  loopback listeners is the goal.
- Windows file-system ACLs apply to the pipe object.
- The OS reports the connecting process, so the peer check that MT5 already
  does (`services/mt5_adapter/app.py:659-681`) becomes an API call instead of a
  TCP table lookup.

Fallbacks, in order, for non-Windows and for older builds:

1. AF_UNIX socket at `$TMPDIR/niblit-core.sock` on Linux/macOS/Termux. This is
   already implemented in `modules/platform_compat.py:50-95`.
2. Loopback TCP on the port the module already owns. Used only during a phase
   where the old listener still exists. The contract is transport-neutral, so
   this path returns the same envelope.

This preserves `modules/platform_compat.py` rather than replacing it: the pipe
is a third branch in the same helper.

### Framing

- One frame = 4-byte big-endian unsigned length, then UTF-8 JSON.
- Maximum frame 4 MiB. Larger payloads use `artifacts` and pass a reference.
- The server answers on the same connection, in order. Pipelining is allowed;
  multiplexing is not required.
- A frame that is not valid JSON or fails the envelope schema closes that
  connection with `validation_failed` and an audit record.

### Access control

| Check | Mechanism |
|---|---|
| Pipe security | Security descriptor: owner = current user, no `Everyone`. Created with `multiprocessing.connection.Listener(address=r'\\.\pipe\niblit-core', family='AF_PIPE')` and an `authkey` loaded from `secrets/ipc.key` (file mode restricted). |
| Client proof | The `authkey` HMAC proves the client holds the key. This replaces a bearer token for local processes. |
| Peer identity | `GetNamedPipeClientProcessId` (ctypes) fills `caller.process`; the server compares image and boot id. Used for audit and for refusing a process outside the install tree. |
| Principal scope | `caller.principal_id` must resolve in `modules/external_identity.py`. A process principal is granted a fixed scope at start, not per call. |
| Approval | Recomputed digest, as in §2. |
| Deadline | Server-side timer; the handler is cancelled and answers `deadline_exceeded`. |

Unnamed-pipe bypass is not possible: a process that lacks `secrets/ipc.key`
cannot authenticate even if it opens the pipe.

### Version negotiation

1. Client sends `envelope_version`.
2. Server compares major. Different major → `unsupported_envelope_version`
   with `detail.supported: ["niblit.ipc/1"]`. No fallback, no guessing.
3. Same major, lower minor → served.
4. Same major, higher minor → served only if every unknown field is optional;
   otherwise `unsupported_envelope_version`.
5. `GET`-like capability discovery is `kernel.health` with
   `params.detail = "summary"`, which reports the served version.

---

## 6. Conformance rules for implementers

1. No method is added without a schema in this file and an ADR if it changes
   authority.
2. A handler receives `params` only. It never reads the socket or the HTTP
   request.
3. A handler returns `result` or raises; the dispatcher builds the error.
4. Every state-changing handler writes the trace record defined in
   `02-STATE-MACHINE.md` §5 before it returns.
5. Handlers are pure with respect to identity: they receive
   `principal_id`, they never infer it.
6. Old HTTP routes stay until the phase gate for that module passes. The
   contract is additive first, subtractive last.

---

## 7. What each call still needs

| Call | Schema here | Owner module | Old route to retire |
|---|---|---|---|
| `kernel.health` | yes | `kernel/` | none |
| `infer.chat` | yes | `modules/model_orchestrator.py` | `/v1/inference/chat` (internal use only) |
| `lean.analyze` | yes | `modules/evaluation_jobs.py` | 8792 (internal use only) |
| `memory.search` | yes | `modules/memory_laboratory` | `/api/memory/search` |
| `memory.upsert` | yes | `modules/memory_laboratory` | `/api/v1/memory/upsert` |
| `venue.account` | yes | `modules/venue_desk.py` | `/api/venues/mt5/account` |
| `venue.positions` | yes | `modules/venue_desk.py` | `/api/venues/mt5/positions` |
| `venue.intent.propose` | yes | `modules/venue_desk.py` | `/api/venues/mt5/intents` |
| `venue.intent.execute` | yes | `modules/venue_desk.py` | `/api/venues/mt5/intents/{id}/execute` |
| `desktop.execute` | yes | `modules/desktop_commander.py` | 8796 (internal use only) |
| `command.execute` | yes | `modules/core_tool_runtime.py` | `/api/commands/execute` |
| `task.admit` | yes | `modules/task_admission.py` | 8772 local-tutor admission |
| `approval.issue` | yes | `modules/approval_authority.py` | none |
| `approval.consume` | yes | `modules/approval_authority.py` | none |

"Internal use only" means the listener is removed from the default start set in
P6. Remote clients keep HTTP on the MCP edge.
