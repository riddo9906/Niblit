# 02 — Core state machine

One machine inside Core is the single source of truth for "what state are we
in, and may this happen now". Today that truth is spread over five stores and
four vocabularies.

Status: proposal for ADR-0003. The machine wraps existing stores. It does not
replace them.

---

## 1. Today's five truths

| Store | Vocabulary | File |
|---|---|---|
| Runtime manager | `created, loaded, ready, stopping, stopped` | `RUNTIME_ARCHITECTURE.md` §Lifecycle |
| Module registry | free text, per module status dict | `modules/aios_layer_registry.py` |
| Task admission | `pending, approved, running, denied, expired, interrupted` | `modules/permission_manager.py:82-130` |
| Trade intent | `AWAITING_APPROVAL, APPROVED, SUBMITTING, BROKER_ACCEPTED, OPEN, RECONCILED, REJECTED, FAILED, CANCELLED, EXPIRED` | `modules/venue_desk.py:41-42` |
| Executor approval / lease | `approved, consumed, expired` + lease `active, released` | `modules/executor_api.py:54-80` |

Each is correct for its own scope. None of them can answer the question the
operator actually asks: "was this allowed, by whom, against which arguments,
and what happened next".

---

## 2. Scope of the machine

The kernel machine owns four nested machines and one log.

```
runtime
 └─ module            (cloud, lean, trading, ui, memory, mcp ...)
     └─ task         (one admitted unit of work)
         └─ action   (one side effect: order, desktop action, write)
             └─ approval   (the human yes that a live action needs)
```

`action` and `approval` are separate machines because authority and execution
have different lifetimes: an approval may expire before the action runs, and an
action must not run because an approval merely exists.

---

## 3. States and transitions

### Status of each transition

The allow-list that exists today is `core/runtime_manager.py:235-246`:
`created→loaded`, `loaded→ready`, `ready→stopping`, `stopping→stopped` and
`created→ready`. It has no `degraded` and no `draining` state. Rows marked
**(new)** are proposals in this document: the allow-list must be extended in
the same change, with a test, before any row is described as present.
`_transition_lifecycle` refuses and logs an illegal move at
`core/runtime_manager.py:248-258`.

### 3.1 Runtime

| From | To | Who may fire | Guard | Enforced by (today) |
|---|---|---|---|---|
| `created` | `loaded` | Core boot (`main.py:765`) | all required modules registered | `core/runtime_manager.py:108` |
| `loaded` | `ready` | Core boot | `kernel.health` reports every required module `active` | `core/runtime_manager.py:111` |
| `ready` | `degraded` | watchdog | any required module `degraded`, or a guardrail check fails | **new** — extend `core/runtime_manager.py:235-246` |
| `degraded` | `ready` | watchdog | module recovered and stayed healthy for 60 s | **new** — same allow-list |
| `ready`/`degraded` | `draining` | operator, signal handler (`main.py:221`) | no `action` in `SUBMITTING` | **new**; `main.py:221` handles the signal today |
| `draining` | `stopped` | Core | all tasks sealed | `core/runtime_manager.py:241` |

A transition not in this table is refused and logged, the same rule the current
runtime manager already applies (`core/runtime_manager.py:248-258`).

### 3.2 Module

| From | To | Who may fire | Guard | Enforced by (today) |
|---|---|---|---|---|
| `registered` | `booting` | loader | its start file resolves | `modules/aios_layer_registry.py:311` registers; there is no `booting` state today |
| `booting` | `active` | loader | its health probe passes inside its budget | **new** — `modules/aios_layer_registry.py:373` has health checks but no transition |
| `booting` | `degraded` | loader | probe fails or budget expires | **new** |
| `active` | `degraded` | watchdog | N consecutive probe failures (N=3) | **new** |
| `degraded` | `active` | watchdog | probe passes 3 times | **new** |
| any | `stopped` | operator, drain | no owned action in flight | **new**; registry has no stop transition (`:429` reports status only) |

Module health probes reuse the `health_url` values in
`config/runtime.r23.json`, so the machine does not invent a second health
source. `modules/aios_layer_registry.py:373-415` `health()` is the existing
check runner and stays the executor of each probe.

### 3.3 Task

| From | To | Who may fire | Guard | Enforced by (today) |
|---|---|---|---|---|
| `planned` | `authorized` | operator approval, or an auto-authorized capability | digest matches a stored approval, or the capability is not `operator_only` | `modules/permission_manager.py:93-130` (learning), `modules/approval_authority.py:131` (tools) |
| `authorized` | `running` | `TaskAuthority` (`modules/task_admission.py:52`) | exactly one owner holds the admission | `modules/task_admission.py:212` `admitted`, `:258` `task_owned` |
| `running` | `succeeded` | worker | result has a verification block | **new** — no verification field today |
| `running` | `failed` | worker | result has an error code | worker; codes are ad hoc today |
| `running` | `cancelled` | operator | no ambiguous external effect in flight | `modules/task_admission.py:23-32` cancellation helpers |
| `running` | `held` | admission | owner lost the lease, effect not yet sent | `modules/task_admission.py:32-46` (`Ambiguous`, `AdmissionBusy`) |
| `held` | `running` | admission | same owner re-claims with the same idempotency key | **new** — the reason string exists, the reclaim does not |
| `succeeded`/`failed`/`cancelled` | `sealed` | Core | audit row written | **new** — `kernel_transitions` (§5) |

`held` mirrors the existing `Ambiguous`/`uncertain` handling
(`modules/task_admission.py:32-46`). It must never auto-retry a send.

### 3.4 Action (side effect)

| From | To | Who may fire | Guard | Enforced by (today) |
|---|---|---|---|---|
| `proposed` | `authorized` | Core | guardrails of §6 pass | `modules/venue_desk.py:459-482` (propose) |
| `authorized` | `dispatching` | Core | approval consumed atomically | `modules/venue_desk.py:545-560` (`APPROVED` → `SUBMITTING`) |
| `dispatching` | `confirmed` | adapter | broker or tool reports success | `modules/venue_desk.py:619-624` (`BROKER_ACCEPTED`/`REJECTED`) |
| `dispatching` | `rejected` | adapter | explicit refusal | same lines |
| `dispatching` | `unknown` | Core | no answer inside deadline | `modules/mt5_live_orders.py:15-24` (`UNKNOWN`) |
| `unknown` | `reconciled` | reconciler | broker state read and matched | `modules/mt5_live_orders.py:15-24` (`RECONCILED`); no reconciler loop verified |
| `unknown` | `failed` | reconciler | broker state read, effect absent | same; **unverified** loop |
| `confirmed` | `settled` | reconciler | position/result observed | **new** — `position_verified` is read once (`venue_desk.py:607-615`), not tracked as a state |

This is the same shape as `LiveExecutionState`
(`modules/mt5_live_orders.py:15-24`) and `SUBMITTING` in `venue_desk.py`. The
kernel machine adopts their names rather than translating.

### 3.5 Approval

| From | To | Who may fire | Guard | Enforced by (today) |
|---|---|---|---|---|
| (none) | `pending` | any caller through `approval.issue` | caller authenticated; digest computed | `modules/approval_authority.py:131-178` |
| `pending` | `approved` | **operator only** (`niblit.operator` role) | id matches, digest matches, not expired | `modules/approval_authority.py:180-300` |
| `pending` | `denied` | operator only | same checks | `modules/approval_authority.py:303-365` |
| `pending` | `expired` | clock | `expires_at <= now` | `modules/approval_authority.py:238-244` (set on read) |
| `approved` | `consumed` | Core, inside the action transaction | digest matches action params | `modules/approval_authority.py:367-430`; executor variant `modules/executor_api.py:188-260` |
| `approved` | `expired` | clock | `expires_at <= now` | `modules/executor_api.py:228-240`; the tool path expires on next read |

No other transitions. `consumed` is terminal — this is the existing
`approval_replayed` behaviour at `modules/approval_authority.py:367-430` and
`modules/executor_api.py:221-226`.

---

## 4. Who is who

| Actor | Identity source | May fire |
|---|---|---|
| Operator (Riyaad) | `niblit.operator` role via operator UI/phone (`modules/approval_authority.py:180-200`) | approve, deny, cancel, drain, emergency stop |
| Core | process identity, `secrets/ipc.key` | propose, authorize, dispatch, seal, reconcile |
| Scheduler | `aios_scheduler`, admission owner | start tasks, watchdog transitions |
| Adapter | per-edge proof (peer PID for MT5) | confirm, reject |
| Remote client | OAuth principal | propose only; never approve |

The operator is the only actor who can move `pending → approved`. A model, a
tool, a gateway or a service token cannot. This is the existing rule; the
machine makes it structural instead of incidental.

---

## 5. Trace record

Every accepted transition writes one row, before the effect and again after it
where the effect is external.

```json
{
  "seq": 18422,
  "at": 0.0,
  "trace_id": "9a1e...",
  "machine": "action",
  "entity_id": "intent:3f2c...",
  "from": "authorized",
  "to": "dispatching",
  "actor_class": "core|operator|scheduler|adapter",
  "actor_id": "desktop_operator",
  "approval_id": "niblit-apr-...",
  "action_digest": "sha256:...",
  "idempotency_key": "sha256:...",
  "reason": "operator approved one live order",
  "evidence": {"params_digest": "sha256:...", "prev_row_hash": "sha256:..."}
}
```

Storage: one append-only SQLite table `kernel_transitions` in
`NIBLIT_DATA_DIR`, WAL mode, no update or delete privileges for the runtime
user. `prev_row_hash` chains rows so a deleted row is visible.

Rules:

1. Write before the state changes. A failed write refuses the transition
   (`audit_unavailable`, as in `_record_core_audit`,
   `modules/approval_authority.py:60-100`).
2. The row is redacted: no tokens, no account numbers beyond the masked form
   the desk already returns.
3. `trace_id` comes from `modules/telemetry.py`, so the same id appears in
   spans and in this table.
4. Reconciliation writes its own row with `actor_class: core` and
   `reason: reconciled`.

---

## 6. Guardrails as transition predicates

Each row is an existing rule. The machine must enforce it at the named
transition, and the existing test must keep passing.

| # | Guardrail | Where it lives today | Predicate on | State |
|---|---|---|---|---|
| G1 | Live lot cap 0.01 | `modules/mt5_live_orders.py:32` (`max_volume: 0.01`), env clamp `:48` | `action.authorized` for `venue.intent.execute` | exists |
| G2 | One open live position | `modules/mt5_live_orders.py:35` (`max_open_live_positions: 1`) | `action.authorized`, re-checked at `dispatching` | exists |
| G3 | One order per day | **not found in code** (see audit F9) | `action.authorized` | **missing — must be added in P4** |
| G4 | Riyaad's yes for each live order | `modules/approval_authority.py` (digest-bound, single use); `modules/venue_desk.py:513-536` (`plan_hash`) | `approval.pending → approved`, then `action.dispatching` | exists |
| G5 | Approval bound to arguments | `canonical_action_digest` (`modules/approval_authority.py:36-57`) | `approval.consume` | exists |
| G6 | Approval used once | `status='consumed'` with `WHERE status='approved'` (`:400-412`) | `approval.consumed` | exists |
| G7 | Demo account only | `modules/venue_desk.py:565-570` (`classification != "DEMO"` → 403) | `action.authorized` | exists |
| G8 | Fresh market data | `modules/venue_desk.py:571-575` (`tick["fresh"]`) | `action.dispatching` | exists |
| G9 | Price drift invalidates approval | `modules/venue_desk.py:585-600` | `action.dispatching` → back to `proposed` + approval reset | exists |
| G10 | Plan terms immutable after approval | `plan_hash` compare (`:577-590`) | `action.dispatching` | exists |
| G11 | Emergency stop | `modules/venue_desk.py:657-672` (`control.emergency_stop`) | `action.proposed` and `action.dispatching` | exists |
| G12 | Kill switch for live orders | `modules/mt5_live_orders.py:68-100` (flag file + env) | `action.proposed` | exists |
| G13 | Daily loss cap | `modules/mt5_live_orders.py:34,50` (`max_daily_loss_cash`) | `action.proposed` | exists |
| G14 | Demo session ceilings | `modules/core_trading_sessions.py:36-51` (`risk_fraction`, `max_volume`, `max_daily_loss`, `max_positions` 5, `max_entries` 10) | task admission for a demo session | exists — separate path from G1/G2 |
| G15 | Port 8799 stays empty | `modules/remote_activation_preflight.py` | `runtime.ready` | exists |
| G16 | No live trading unless explicitly enabled | `modules/mt5_live_orders.py:115-120` (`NIBLIT_MT5_LIVE_ENABLED`) | `action.proposed` | exists |

Notes that must survive migration:

- **G1 vs G14 are different paths.** `0.01` is the live cap; the demo session
  cap is `0.10` with a verified per-symbol ceiling. Do not merge them.
- **G3 does not exist yet.** The blueprint must not describe it as present. P4
  adds it with a test, defaulting to 1 order per UTC day per live account, and
  it must be readable at `kernel.health.guardrails.daily_order_count`.
- **G4 needs the human in the loop per order.** No batch approval, no standing
  consent. The existing `approve_once` semantics stay
  (`modules/permission_manager.py:11`, `permission_grant_once`).

---

## 7. Invariants the machine checks on every transition

1. An action cannot reach `dispatching` without a `consumed` approval whose
   digest equals the action's parameter digest.
2. An approval cannot be consumed by an action whose `entity_id` differs from
   the one it was issued for.
3. A task cannot run without one admission owner.
4. A live action cannot exist while `emergency_stop` is `active`.
5. `open_live_positions <= 1` and `volume <= 0.01` at `dispatching`.
6. `daily_order_count <= 1` at `dispatching` once G3 lands.
7. `trace_id` is present and non-empty on every row.
8. No row is written for a refused transition; refusals produce a
   `kernel.transition.refused` event with the code, so a refusal is still
   auditable.

---

## 8. What this replaces, and what it does not

- It does **not** replace the intent table in `modules/venue_desk.py` or the
  approval table in `modules/approval_authority.py`. Those stay the durable
  records; the machine reads and writes them inside one transaction.
- It **does** become the only place that decides whether a transition is legal.
  Modules call `kernel.transition()` instead of comparing state strings.
- It **does** give `kernel.health` the guardrail counters the UI needs, from
  one source.

## 9. Tests this needs

| Test | Proves |
|---|---|
| `tests/test_approval_authority.py` (exists) | digest binding and single use still hold |
| `tests/test_executor_api.py` (exists) | approval/lease consumption still holds |
| `tests/test_joint_trading_safety.py` (exists) | cross-module trading safety still holds |
| `tests/test_core_trading_sessions.py` (exists) | demo ceilings still hold |
| new `tests/test_kernel_state_machine.py` | every illegal transition is refused and logged |
| new `tests/test_daily_order_cap.py` (P4) | G3 holds, including after a restart |
| `tests/test_desktop_binding_contract.py` (exists) | operator binding still holds |

No trading test may be skipped to make a phase pass. If a phase breaks one,
the phase rolls back.
