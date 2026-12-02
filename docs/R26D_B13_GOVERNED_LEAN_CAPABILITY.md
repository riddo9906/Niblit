# R26D+ — B13: Lean analysis as one governed Core capability

Date: 2026-11-29
Owner: Core (`modules/lean_analysis_capability.py`)
Contract: `niblit.lean-analysis/1`, capability `quant.lean_analysis` v1.0.0
Evidence: `D:/NiblitAIOS/r26e-evidence/b13/`

## What was actually missing

Lean analysis was already implemented and already reachable:

- `modules/lean_analysis_client.py` validates the request/response against
  `contracts/lean_analysis.schema.json`, carries `request_id`, optional bearer
  auth, connect/read timeouts, W3C trace injection and a response digest.
- `market_api._lean_evidence` and `core_trading_sessions._attach_lean_analysis`
  call it from decision paths.
- `control_api.CAPABILITIES` probes it for health, and the workspace registry
  named `quant.lean_analysis` as a capability.

None of that made it a *capability*: there was no discoverable tool on the
governed loop, no input schema, no workspace boundary, no actor identity and no
audit record. The gap was entirely governance, not computation.

## Decision (ADR)

**Context.** Core has one governed execution path: `LlmToolLoop` plus
`GOVERNED_COMMAND_METADATA` in `modules/core_tool_runtime.py`. Chat, Command and
every workspace share it. A second client or a parallel registry would fragment
authority and audit.

**Decision.** Register the existing Lean client as a native capability on that
same loop, in `modules/lean_analysis_capability.py`, and pass caller identity
through a context-local command scope rather than through model-supplied
arguments.

**Consequences.**

- One Lean client, one schema, one dispatcher, one audit trail.
- The model can ask for quantitative evidence; it cannot place, approve or
  authorise an order. The capability's own result states
  `authority: evidence_only`.
- Read-only analysis needs no operator grant. It declares permission
  `analysis:run` so a future policy layer can require it without changing the
  capability.
- A failed analysis is a status, never a number: `unavailable`, `rejected`,
  `invalid_response`, `insufficient_lookback` or `denied`.

## Implementation

| File | Change |
|---|---|
| `modules/lean_analysis_capability.py` | New: closed input schema, request validation, workspace boundary, telemetry span, audit, result/refusal envelope |
| `modules/core_tool_runtime.py` | `COMMAND_SCOPE` context + `command_scope()`/`current_command_scope()`; capability registered in `build_governed_tool_loop`; `execute_governed_command` accepts `workspace_id`/`actor_id` and binds them around dispatch |
| `server.py` | `CommandExecuteRequest` carries optional `workspace_id`/`actor_id`; passed to the governed boundary |
| `modules/workspace_registry.py` | Market Desk and Research now declare `quant.lean_analysis` (they were the intended surfaces but did not name it) |
| `tests/test_lean_analysis_capability.py` | New acceptance suite: registration, schema, success, refusal matrix, command boundary |

Tool name: `run_lean_analysis`. Registered metadata: provider `niblit.core`,
`risk_class: none`, `side_effect_level: read_only`,
`requires_authorization: false`, `permissions: ["analysis:run"]`,
`allowed_workspaces: [chat, command, construction, market, research]`
(derived from `workspace_registry` plus the two governed surfaces).

## Validation before any network call

Symbol shape, timeframe shape, 1–500 candles, per-candle finite numeric
OHLC + non-negative volume, `high >= max(open, close)`, `low <= min(open, close)`,
strictly increasing unique timestamps, at most 20 unique algorithm ids, optional
`max_age_seconds` freshness budget (stale or future data refused), optional
`request_id`. Only then is the existing client called.

## Live evidence (29 Nov 2026)

Baseline preserved: Core `9057d05`, Cloud `5a3f203`, UI `473b382`, Lean
`cc56727`; doctor exit 0 with dependency order
`cloud → lean → mt5_adapter → lean_trading_runtime → qdrant → freqtrade → core → ui_dev`;
managed identities matched; paper account sha256 `49dc15eb…` unchanged;
`legacy paper_state.json` untouched.

Registration record (`/api/capabilities/registry`):

```
tool_id=run_lean_analysis provider=niblit.core native version=1.0.0
risk_class=none side_effect=read_only requires_authorization=false
permissions=["analysis:run"]
allowed_workspaces=[chat, command, construction, market, research]
schema_hash=d9e032d71117330a…
```

Real governed request (`live_governed_lean.py` → `POST /api/commands/execute`,
bars from Core's real provider path, symbol `BTC/USDT:USDT`, 5m, 200 bars):

| Field | Value |
|---|---|
| envelope | `success` |
| capability | `quant.lean_analysis` v1.0.0 |
| workspace / actor | `market` / `desktop_operator` |
| Lean HTTP | 200, 32.9 ms, `http://127.0.0.1:8792` |
| bars used / required | 200 / 51 |
| algorithms | bollinger_reversion, ema_triple_cross, macd_momentum, rsi_mean_reversion, supertrend_atr — all v1.0.0 |
| evidence ids | dataset + features + 5 signals |
| dataset / feature sha256 | `8d0814d8…` / `f4f33141…` |
| trace id | `8247013fa5bf8f21f457dcfd572425ae` |
| audit recorded | true |

Live refusals through the same boundary:

| Case | Result |
|---|---|
| workspace `settings` | `denied` / `workspace_not_permitted` (no Lean call) |
| `high < low` candle | `rejected` / `invalid_ohlc` |
| extra argument `injected` | envelope `rejected`, `unknown keys ['injected']` |

Every attempt, including denials, is persisted in `execution_records` and
`audit_events` with workspace, actor, request id, capability version and outcome.

## Refusal matrix (tests)

Covered by `tests/test_lean_analysis_capability.py`: workspace not permitted
(3 surfaces), unscoped caller defaults to the governed Chat surface, invalid
symbol/timeframe/candle count, empty candles, duplicate timestamps, unordered
candles, invalid OHLC, NaN/Infinity, stale data, future data, too many
algorithms, connection refused, timeout, Lean 422 with reasons, insufficient
lookback, off-contract response, mismatched `request_id`, unknown argument keys,
and the command boundary passing workspace/actor.

Live-run status: 29 passed (capability suite); 44 passed / 4 skipped for that
suite together with the existing Lean client suite (the 4 skips require
`NIBLIT_LEAN_REPO`, which the final run set).

## Verification commands

```
pytest tests/test_lean_analysis_capability.py -q
NIBLIT_LEAN_REPO=C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos \
  pytest tests/test_lean_analysis_client.py -q
powershell -File scripts/niblit-runtime.ps1 doctor
python D:/NiblitAIOS/r26e-evidence/b13/live_governed_lean.py
```

## Limitations (stated, not hidden)

- **Unauthenticated remote access** is refused by the transport boundary: Core
  binds `127.0.0.1:8801`, so no non-loopback caller can reach
  `/api/commands/execute`. Per-request authentication and rate limiting at that
  boundary remain Stage 6 (security) work; the capability's identity currently
  comes from the calling surface, not from a verified token.
- **Trace propagation is emitted but not yet observed end-to-end.** Core's span
  id is returned; Lean joining the same trace and a collector receiving both
  spans is B15.
- **Candle provenance is the caller's.** The capability validates structure and
  optional age, not the truth of the series; the result says so.
- `market_api` and `core_trading_sessions` still call the client directly on
  their internal decision paths. That is deliberate: they are not model-facing
  execution paths, and changing them would risk decision behaviour in this
  slice. They share the same client and contract, so there is no second
  implementation.

## Rollback

Remove the `register` call from `build_governed_tool_loop`, the `command_scope`
wrapper in `execute_governed_command`, and the module + test file; restart Core.
No data migration was performed. Audit rows already written stay as history.
