# R25 — Venue capabilities in the R23 governed registry

## The defect this closes

R24 shipped a working multi-venue desk. `modules/venue_desk.py` owned a FastAPI
router at `/api/venues/*` and it did real work: it read the MT5 demo account
through the isolated adapter, read Binance Testnet market data, read Freqtrade,
and ran a plan-hash-bound trade-intent lifecycle.

But `grep -n "capab\|registr\|tool" modules/venue_desk.py` returned **nothing**.
The module had no relationship with the R23 capability architecture at all:

* `modules/capability_registry.py` did not know MT5, Binance or Freqtrade existed;
* `CapabilityRegistry.record_loop_tools` therefore never snapshotted them;
* `LlmToolLoop` had no schema for them, so no GGUF model could propose one;
* the permission manager had no entry, so there was nothing to check;
* the only caller was the HTTP router itself — a parallel route beside the
  governed loop, not through it.

A working gateway is not a capability. That gap is what R25 closes.

## What was added

One new module, `modules/venue_capabilities.py`, plus one registration call in
`build_governed_tool_loop`.

The module does not implement venue logic. Every capability calls the **same
service function the router calls** (`venue_desk.overview`, `venue_desk.mt5_account`,
`venue_desk.mt5_market`, `venue_desk.binance_market`, `venue_desk.freqtrade_status`,
`venue_desk.create_intent`, …). There is one implementation per operation and two
ways to reach it: the human HTTP route and the governed model route.

Registration goes through `LlmToolLoop.register_capability`, the same call used
by research, workspace, Docker, MCP and skill tools. That means each capability
inherits, without any new code:

| Property | Provided by |
|---|---|
| Schema validation | `LlmToolLoop._validate_call` |
| Permission check | `LlmToolLoop._require_authorization` → `GOVERNED_COMMAND_METADATA` |
| Dispatch | the single `_tool_map` |
| Registry snapshot | `CapabilityRegistry.record_loop_tools` |
| Audit | the loop's trace and the registry's `execution_records` |

The registration is placed **before** `registry.publish_all(loop)` and
`record_loop_tools(loop)` in `build_governed_tool_loop`, so the capabilities are
recorded as first-class tools on the very first sync (registry went 119 → 130).

## Published capabilities

| Capability | Side effect | Authorization | Risk |
|---|---|---|---|
| `venue_overview` | read_only | no | none |
| `mt5_demo_account_status` | read_only | no | none |
| `mt5_terminal_status` | read_only | no | none |
| `mt5_symbol_metadata` | read_only | no | none |
| `mt5_market_snapshot` | read_only | no | none |
| `mt5_open_positions` | read_only | no | none |
| `mt5_trade_history` | read_only | no | none |
| `binance_testnet_market_snapshot` | read_only | no | none |
| `freqtrade_runtime_status` | read_only | no | none |
| `venue_trade_intents` | read_only | no | low |
| `mt5_propose_trade_intent` | **mutation** | **yes** (`command.venue_propose_intent`) | medium |

## The authority boundary, and why it is structural

There is **no capability that submits, modifies, closes or approves an order**.
This is not a flag that can be flipped; the schema does not exist on the loop.

The strongest control R25 could add here is the absence of a capability. A model
cannot be prompt-injected into calling `mt5_execute_trade` because no such tool
is registered, and `mt5_propose_trade_intent` can only produce a proposal in
`AWAITING_APPROVAL` — approval requires a human operator presenting the exact
plan hash through the Core or mobile approval surface.

The test `no_order_execution_capability_published` asserts this against the live
registry rather than trusting the source tree.

## Metadata that makes discovery work

Each capability carries registry metadata, which `record_loop_tools` persists to
`tool_records`:

```python
{"provider": "niblit.venue_desk", "provider_type": "native", "version": "r25.1",
 "scope": "trading_venue", "category": "MT5",
 "risk_class": "none", "side_effect_level": "read_only",
 "requires_authorization": False,
 "keywords": ["mt5", "market", "price", "quote", "bid", "ask", "spread", ...]}
```

`keywords` is not decoration: `modules/agent_capability_index.retrieve_capabilities`
runs field-weighted BM25 over the schema and metadata to choose the ≤12 tools a
model is shown. Without the keyword field a venue tool would rarely rank for a
natural-language question. Measured: "Show me the current MT5 quote and recent
candle data for BTCUSDm." ranks `mt5_market_snapshot` first out of 130 tools.

## Request routing

Registering a capability is necessary but not sufficient — Chat must reach it.
`server.py` previously sent only repository questions to `_run_governed_agent_chat`
via `_AGENT_REPO_CUE`. A new `_VENUE_CUE` extends the same branch:

```python
if _AGENT_REPO_CUE.search(text) or _VENUE_CUE.search(text):
    return _run_governed_agent_chat(...)
```

The route is still the governed agent chat: the *model* selects the tool from
candidates supplied by the registry. Nothing is hardcoded.

## Two model-capability findings worth recording

Both were found by running the real model, and both were fixed in the service
layer rather than by loosening a control.

1. **Timeframe spelling.** qwen2.5-coder-3b emitted `timeframe: "5m"`; the adapter
   accepts `M5`. Core correctly rejected it and the model truthfully reported the
   rejection. `venue_desk._normalize_timeframe` now accepts `5m`/`15m`/`1h`
   spellings and still refuses anything unsupported.
2. **Argument-generation failure on a three-property schema.** The loop requires
   exactly one native or structured tool call. With `symbol` + `timeframe` +
   `count` the 3B model sometimes answered in prose instead, producing a 502. The
   `count` property was removed (the service already caps at 40), after which the
   workflow passed. This is a small-model limitation, documented rather than
   hidden: the loop's strictness was not reduced.

Both fixes are covered by the acceptance runs.

## How to verify

```bash
cd D:/NiblitAIOS/repositories/Niblit
PYTHONPATH=. python scripts/r25_gguf_venue_discovery.py        # 5 model workflows
PYTHONPATH=. python scripts/r25_capability_governance_tests.py # 13 refusals
curl -s http://127.0.0.1:8801/api/capabilities/registry | head
```

Evidence: `D:/NiblitAIOS/r25-evidence/r25-gguf-venue-discovery.json` and
`r25-governance-tests.json`.
