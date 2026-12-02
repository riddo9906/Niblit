"""Diagnostic: why does the MT5 market workflow fail argument generation?"""

from __future__ import annotations

import json

from modules.llm_tool_loop import LlmToolLoop, ToolCallError
from modules.venue_capabilities import register_venue_tools

INTENT = "Show me the current MT5 quote and recent candle data for BTCUSDm."

loop = LlmToolLoop()
register_venue_tools(loop)
try:
    outcome = loop.chat(messages=[{"role": "user", "content": INTENT}],
                        model="qwen2.5-coder-3b", request_id="r25diag")
    print("OK", outcome.get("text", "")[:200])
    print("trace", json.dumps(outcome.get("trace"), indent=1)[:600])
except ToolCallError as exc:
    print("ToolCallError:", exc)
except Exception as exc:  # noqa: BLE001
    print(type(exc).__name__, exc)

# What does the ranking hand the model for this intent?
from modules.agent_capability_index import retrieve_capabilities
names = retrieve_capabilities(INTENT, loop._schemas, loop._tool_metadata, top_k=12)
print("candidates:", names)
print("schema:", json.dumps(loop._schemas["mt5_market_snapshot"]["function"]["parameters"]))
