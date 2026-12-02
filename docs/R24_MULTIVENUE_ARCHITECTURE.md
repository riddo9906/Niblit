# R24.1 — Multi-Venue Architecture

## 1. System view

```
Desktop (niblit-ui)          Android (ai.niblit.mobile)
        │                            │
        │ HTTPS/browser              │ authenticated mobile gateway
        └──────────────┬─────────────┘
                       ▼
              NIBLIT CORE  (authority)
        identity · intent · approval · risk · idempotency · audit
                       │
        ┌──────────────┼───────────────────────────┐
        ▼              ▼                           ▼
  /api/venues/mt5  /api/venues/binance/*   /api/venues/freqtrade/*
        │              │                           │
   MT5 adapter    CCXT public Testnet        Freqtrade REST (dry-run)
   (3.10 venv)     market data only          Docker, read-only probe
        │
   terminal64.exe → Exness demo broker

  Lean Algos (8792) ── deterministic calculations, consumed by contract
  Cloud (8791)      ── native GGUF cognition, proposal/explanation only
```

Lean and Cloud are intelligence pillars. Neither is a trading system: they cannot
authorize, submit or mutate a venue.

## 2. Ownership boundaries

| Responsibility | Owner | Not permitted |
|---|---|---|
| Identity, approval, risk policy, execution authorization | Core | adapter, model, gateway, app |
| Broker transport and demo guard | MT5 adapter | Core may not bypass the demo guard |
| Quantitative computation | Lean | Core/Cloud duplicating algorithms |
| Language reasoning | Cloud GGUF | Cloud issuing orders |
| Mobile operator surface | Android via gateway | direct venue access |
| Simulated execution | Freqtrade (dry-run) | claiming exchange Testnet proof |

## 3. Single-writer execution rule

Core holds one idempotency key per intent (`niblit-ti_<16 hex>`). The adapter independently
records every accepted key in SQLite and refuses reuse. A second submission with the same
key returns HTTP 409 at both layers. Freqtrade is dry-run, so it cannot create exchange
orders at all.

## 4. Environment separation

| Environment | Balance | Real money | Verified in R24 |
|---|---|---|---|
| MT5 DEMO | USD 10 006.50 (virtual) | no | yes, real broker execution |
| Binance Spot TESTNET | unknown | no | market data only |
| Binance USDⓈ-M TESTNET | unknown | no | market data only |
| Freqtrade DRY-RUN | simulated wallet | no | process + REST reachable |

Balances are never summed across environments. `/api/venues/overview` reports each venue
with its own environment label.

## 5. What is and is not implemented

**Integrated and verified**
- MT5 demo: full lifecycle (see `R24_MT5_INTEGRATION.md`).
- Binance Spot + USDⓈ-M: keyless Testnet public market reads through CCXT.
- Freqtrade: process identity, version, dry-run configuration and REST reachability.

**Implemented but not verifiable here**
- Nothing else claims execution. Binance execution modules do not exist yet; there is
  deliberately no code path that could place a Testnet order without credentials.

**Not implemented**
- COIN-M contracts, unified portfolio risk, cross-venue correlation exposure,
  Freqtrade trade/backtest ingestion into Core, capability-registry publication of
  venue tools.

## 6. Extension points

To add Binance Testnet execution:
1. Add `modules/venues/binance_spot.py` and `binance_usdm.py` implementing the same
   intent contract as `venue_desk`.
2. Store credentials in the existing secure configuration store; never in code, chat,
   Android, or logs.
3. Register the venue in the ownership table and refuse any second writer.
4. Add contract tests from official fixtures, then real Testnet acceptance with a minimal
   order, and only then change the status from `BLOCKED` to `TESTNET_VERIFIED`.
