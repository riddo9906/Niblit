# R24 — MetaTrader 5 Integration and Adapter Contract

## 1. Why an isolated adapter exists

Core runs on **Python 3.14.6** (`C:\Python314`). MetaQuotes publishes the official
`MetaTrader5` wheel for CPython up to 3.13; there is no cp314 wheel. Installing the
official package into Core is therefore impossible without destabilising the runtime.

The mission requires the official package and forbids a mock adapter. The resolution:

```
Core (3.14)  ──HTTP──▶  adapter service (3.10 + MetaTrader5 5.0.6231)  ──IPC──▶  terminal64.exe  ──▶  broker
```

- Environment: `D:\NiblitAIOS\toolchains\mt5-adapter` (venv, Python 3.10.11)
- Package: `MetaTrader5==5.0.6231` (official wheel, cp310), pinned in `requirements-mt5.txt`
- Service: `services/mt5_adapter/app.py`, loopback-only, no third-party dependencies
- Port: `127.0.0.1:8793`
- Terminal: `C:\Program Files\MetaTrader 5\terminal64.exe`

The adapter attaches to the **already authenticated** terminal session. It never calls
`login()`, never stores credentials, and never changes terminal permissions.

## 2. Verified terminal facts

| Property | Value |
|---|---|
| Terminal build | 6320 |
| Connected | true |
| `trade_allowed` | true |
| `tradeapi_disabled` | false |
| `dlls_allowed` | false |
| Account classification | DEMO (`trade_mode = ACCOUNT_TRADE_MODE_DEMO`) |
| Server | Exness-MT5Trial10 |
| Currency | USD |
| Leverage | 1:2 |
| Symbols total / visible | 341 / 14 |
| Order comment limit | ~19 characters (empirical; longer → retcode −2) |
| Supported filling | FOK and IOC (`filling_mode = 3`); RETURN rejected (10030) |
| `trade_stops_level` | 0 |

Crypto CFDs (`BTCUSDm`, `ETHUSDm`) stream live 24/7. FX and metals were stale during the
session because the FX market was closed; the freshness gate correctly refused them.

## 3. Service contract

All routes bind `127.0.0.1` only and reject non-loopback `Host` headers.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | service + account classification |
| GET | `/v1/terminal` | terminal info, version, permissions |
| GET | `/v1/account` | redacted account state (no login number) |
| GET | `/v1/symbols` | totals, visible list, tradable list |
| GET | `/v1/symbol/{name}` | full contract specification |
| GET | `/v1/tick/{name}` | bid/ask, spread in points, age, freshness |
| GET | `/v1/rates/{name}?timeframe=M15&count=200` | broker candles |
| GET | `/v1/positions` / `/v1/orders` | live broker state |
| GET | `/v1/history/orders?days=N` / `/v1/history/deals?days=N` | broker history |
| POST | `/v1/order/check` | `order_check()` preflight only |
| POST | `/v1/order/send` | demo order; requires ≥12-char idempotency key |
| POST | `/v1/position/modify` | `TRADE_ACTION_SLTP` |
| POST | `/v1/position/close` | opposite deal against the position ticket |
| POST | `/v1/reconcile` | account + positions + orders + history snapshot |

### Adapter-side safety invariants

1. `require_demo()` raises `live_account_blocked` (HTTP 403) for LIVE, CONTEST or UNKNOWN.
2. Every submission requires a durable idempotency key persisted in
   `D:\NiblitAIOS\r24-evidence\mt5-adapter\idempotency.sqlite3`; a used key returns HTTP 409.
3. Volume must satisfy broker `volume_min`, `volume_step`, `volume_max` and the adapter
   ceiling (`NIBLIT_MT5_MAX_MARKET_VOLUME`, default 0.05).
4. Stops are validated against `trade_stops_level` in both directions before submission.
5. Quotes older than 60 s are refused as `stale_market_data` (HTTP 409).
6. Symbols with `trade_mode != 4` are refused as `symbol_not_tradable`.
7. Comments are truncated to 15 characters for this broker.
8. Filling mode is derived from the symbol's real fill flags, never hard-coded.

## 4. Core-side contract

`modules/venue_desk.py` is the only Core consumer.

| Method | Path | Authority |
|---|---|---|
| GET | `/api/venues/overview` | authenticated operator |
| GET | `/api/venues/mt5/{account,terminal,symbols,market,positions,history}` | operator |
| POST | `/api/venues/mt5/intents` | operator; blocked by emergency stop |
| POST | `/api/venues/mt5/intents/{id}/approve` | operator + exact plan hash |
| POST | `/api/venues/mt5/intents/{id}/execute` | operator + approval + revalidation |
| POST | `/api/venues/mt5/intents/{id}/cancel` | operator |
| POST | `/api/venues/mt5/positions/{ticket}/{close,modify}` | operator |
| POST | `/api/venues/emergency-stop`, `/emergency-stop/clear` | operator |
| GET | `/api/venues/audit` | operator |

## 5. Observed defects and their handling

| Defect | Evidence | Handling |
|---|---|---|
| Comment > ~19 chars → INVALID | `scripts/mt5_debug_check.py`: 30-char comment returned `null`; 11-char returned 0 | truncate to 15 |
| `ORDER_FILLING_RETURN` unsupported | retcode 10030 "Unsupported filling mode" | pick FOK/IOC from symbol flags |
| FX/metals stale on weekend | XAUUSDm 99 493 s, EURUSDm 91 453 s | freshness gate blocks execution |
| Delisted symbol | `1INCHUSDm` `trade_mode=0`, tick 845 days old | `symbol_not_tradable` |

## 6. Reproduction

```bash
# 1. adapter (persistent)
cd D:/NiblitAIOS/repositories/Niblit
nohup D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe services/mt5_adapter/app.py \
  > D:/NiblitAIOS/r24-logs/mt5-adapter.log 2>&1 < /dev/null &

# 2. Core picks it up via NIBLIT_MT5_ADAPTER_URL (config/runtime.r23.json)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 restart core

# 3. read-only probes
D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe scripts/mt5_probe_env.py

# 4. real demo lifecycle (submits one 0.01 lot demo order)
python scripts/mt5_demo_lifecycle.py

# 5. governed flow through Core only
python scripts/r24_core_governed_flow.py
```
