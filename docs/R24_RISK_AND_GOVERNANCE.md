# R24 — Risk and Governance

## 1. Trade-intent lifecycle (implemented)

```
create ──▶ AWAITING_APPROVAL ──approve(hash)──▶ APPROVED ──execute──▶ SUBMITTING
                    │                                                  │
                    │ expire (>15 min)                                 ├─▶ BROKER_ACCEPTED
                    ▼                                                  ├─▶ REJECTED
                 EXPIRED                                               └─▶ FAILED
                    │
             cancel ──▶ CANCELLED
```

States are persisted in `NIBLIT_DATA_DIR/trading_intents.db` with the full plan payload,
the plan hash, the approval record, the execution result and an append-only audit table.

## 2. Approval binding

An approval is `{operator, plan_hash, approved_at}`. The plan hash covers the immutable
trade terms only:

```
sha256(canonical_json({symbol, side, volume, sl, tp, risk_usd}))
```

Entry price is deliberately excluded — it is a moving quote, not an immutable term — and
is instead validated at execution as bounded slippage
(`|live − approved| ≤ max(0.25 × stop_distance, 4 × spread)`).

Consequences, both verified:
- approving with a different hash → HTTP 409 "Approval does not match the current plan".
- market moving beyond the band → intent returns to `AWAITING_APPROVAL`, approval cleared,
  audit event `intent.invalidated_by_price_drift`.
- plan terms changing → audit event `intent.invalidated_by_drift`.

## 3. Pre-execution revalidation (all mandatory)

1. Emergency stop inactive.
2. Intent state exactly `APPROVED`.
3. Stored approval hash equals the stored plan hash.
4. Intent not expired.
5. Account still classified DEMO.
6. Broker account identity unchanged since approval.
7. Quote fresh (≤60 s) and valid.
8. Symbol still fully tradable.
9. Live re-derived plan hash unchanged.
10. Entry-price drift inside the approved band.
11. Adapter-side: volume within broker min/step/max and adapter ceiling.
12. Adapter-side: stops respect broker stop level.
13. Adapter-side: idempotency key unused.

Any failure aborts before the broker is contacted, or is rejected by the adapter as a
second, independent line of defence.

## 4. Risk controls implemented

| Control | Where | Verified |
|---|---|---|
| Demo-only execution | adapter `require_demo` + Core `_compute_plan` | yes |
| Live/contest/unknown rejection | adapter (HTTP 403) | yes |
| Stale-data rejection | adapter (409) + Core (409) | yes |
| Spread ceiling | Core (`max_spread_points`) | yes |
| Volume min/step/max | Core + adapter | yes |
| Maximum order volume | adapter (0.05 default) | yes |
| Stop validity vs broker level | adapter | yes |
| Risk amount per trade | Core (tick value × ticks × volume) | yes (USD 2.50 on the acceptance plan) |
| Notional exposure | Core | yes (USD 593.54) |
| Reward/risk | Core | yes (2.0) |
| Duplicate-order prevention | adapter SQLite + Core state | yes (409 twice) |
| Emergency stop | Core control table | yes (423 on new intent) |
| Approval invalidation on drift | Core | yes |

Not implemented: maximum aggregate open risk, daily loss limit, drawdown limit,
concurrent-position cap, session/time restrictions, correlated-exposure checks,
cross-venue margin aggregation. These are listed as outstanding, not claimed.

## 5. Actor isolation

- The GGUF model cannot call the adapter or Core execution paths; it has no credentials
  and no tool that reaches `/api/venues`.
- MCP servers and skills have no venue capability registered, so nothing can be resolved
  to an execution tool.
- Android can only reach `/mobile/venues/*`, which requires a Client Portal session and an
  owner/admin role for control actions; the gateway forwards to loopback Core.
- Freqtrade's API is not used for control in R24.

## 6. Emergency stop semantics

`POST /api/venues/emergency-stop` sets a durable control flag. Effect:

- new intents → HTTP 423
- execution → HTTP 423
- position close/modify → HTTP 423
- existing positions are **not** closed and the response says so explicitly
  (`does_not_close_positions: true`)

Clearing is a separate, audited, operator action.

## 7. Audit

Every state change writes to the `audit` table with actor, action, intent id and JSON
detail: `intent.created`, `intent.approved`, `intent.executed`, `intent.failed`,
`intent.cancelled`, `intent.invalidated_by_drift`, `intent.invalidated_by_price_drift`,
`position.close`, `control.emergency_stop`, `control.emergency_cleared`.
Exposed read-only at `GET /api/venues/audit`.
