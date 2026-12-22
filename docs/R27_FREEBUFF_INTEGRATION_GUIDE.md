# R27 — Freebuff Integration Guide

## What was verified, and what was not

Verified on this machine (2026-11-29): the Freebuff execution environment made
**real authenticated calls** to the running Niblit runtime over REST, using
short-lived tokens minted for `freebuff.agent` and
`freebuff.engineering_operator`, and a full MCP protocol session was driven from
the same environment against `http://127.0.0.1:8794/mcp` (initialize → list tools →
call tools). Evidence: `D:/NiblitAIOS/r27-evidence/live/live-external-*.json`.

**Not verified:** whether the Freebuff desktop client itself has a custom-MCP
configuration surface and where it lives. The gateway exposes a working stdio
transport and a working Streamable HTTP endpoint, but this build did not add or
assert a Freebuff client configuration entry, because its location and schema could
not be established from the installed application. Do not treat the snippet below
as an applied configuration.

The legacy `mcp/server.py` helper and its stale repo `.continue` config were
removed. The live Continue config at `C:\Users\Riyaad\.continue\mcpServers\niblit-mcp.yaml`
still points at the old missing `C:\Users\Riyaad\Documents\GitHub\Niblit\mcp\server.py`;
it was left untouched for Riyaad to update to this gateway on 8794.

## Option A — MCP over stdio (recommended for a local client)

The gateway supports stdio, and the credential is read from the environment (never
argv):

```json
{
  "mcpServers": {
    "niblit": {
      "command": "C:/Python314/python.exe",
      "args": ["-m", "modules.mcp_servers.niblit_gateway_server", "--transport", "stdio"],
      "cwd": "D:/NiblitAIOS/repositories/Niblit",
      "env": {
        "NIBLIT_CORE_URL": "http://127.0.0.1:8801",
        "NIBLIT_EXTERNAL_ISSUER": "http://127.0.0.1:8794",
        "NIBLIT_EXTERNAL_AUDIENCE": "niblit-mcp-gateway",
        "NIBLIT_EXTERNAL_TOKEN": "<short-lived token>"
      }
    }
  }
}
```

Do not commit a token. Mint one per session and keep it short-lived; stdio mode
refuses to start without `NIBLIT_EXTERNAL_TOKEN`.

## Option B — MCP over Streamable HTTP

```json
{"url": "http://127.0.0.1:8794/mcp",
 "headers": {"Authorization": "Bearer <short-lived token>"}}
```

The managed gateway service already listens on `127.0.0.1:8794`; nothing else is
needed.

## Option C — REST

```
GET  http://127.0.0.1:8801/v1/external/health
GET  http://127.0.0.1:8801/v1/external/capabilities
POST http://127.0.0.1:8801/v1/external/invoke
```

## Minting a token

Tokens are issued locally from the same signing key the runtime uses. The secret
lives in `D:/NiblitAIOS/secrets/external-jwt.secret` and is never printed:

```python
import os
os.environ["NIBLIT_DATA_DIR"] = "D:/NiblitAIOS/r21-data"
os.environ["NIBLIT_EXTERNAL_JWT_SECRET"] = open(
    "D:/NiblitAIOS/secrets/external-jwt.secret", encoding="utf-8").read().strip()
os.environ["NIBLIT_EXTERNAL_ISSUER"] = "http://127.0.0.1:8794"
os.environ["NIBLIT_EXTERNAL_AUDIENCE"] = "niblit-mcp-gateway"

from modules import external_identity
token = external_identity.issue_token("freebuff.engineering_operator", ttl_seconds=1800)
```

This is operator tooling, not an OAuth authorization server: no refresh tokens, no
client registration, no network endpoint.

## Recommended workflow for an engineering agent

1. `GET /v1/external/capabilities` — see what the identity may actually execute.
2. `niblit_list_repositories` / `niblit_inspect_repository` — read repository state.
3. `niblit_create_task` — record a plan; every step must be an exposed capability.
4. Retrieve the task; a `PLANNED` task must be authorised before it can run.
5. Mutating or consequential tools (`niblit_request_engineering_change`,
   `niblit_search_research`) return `409 approval_required`: the engineering
   operator cannot self-approve.
6. The human operator authorises and runs. The agent polls `GET /v1/external/tasks/{id}`.

## Operational notes

- The gateway is optional; `scripts/niblit-runtime.ps1 status` shows it beside the
  other managed services, and `doctor` treats it as non-required.
- First call after a Core restart is slow because Core builds the governed loop;
  subsequent calls are dominated by the capability itself.
- Stopping the gateway disconnects external clients and changes nothing in Core,
  trading or inference.
