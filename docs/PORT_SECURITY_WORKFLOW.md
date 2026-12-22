# Live port security workflow

This is the official flow for attacks that arrive at a Niblit HTTP port.
The first live port is Core on `127.0.0.1:8801`.  The gate is one ASGI
middleware (`modules/port_security_gate.py`) that reuses the security spine:
`niblit_cyber_membrane` (InputGuard and AdaptiveFirewall) and
`attack_sandbox` (isolation).  No second analyzer exists.

## 1. Request flow (Core port 8801)

1. The port gate runs first, before CORS, routing, auth or any handler.
2. Isolated client: 403 `port_isolated` on every route except `/sandbox/chat`
and the chat routes (they answer 307 to `/sandbox/chat`).
3. Method check: only GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS pass.
Other methods get 405.
4. Host check: only loopback, tailnet hosts (`*.ts.net`, `100.64.0.0/10`),
`testserver`, and hosts in `NIBLIT_CONTROL_TRUSTED_HOSTS` or
`NIBLIT_PORT_ALLOWED_HOSTS` pass.  Other Host headers get 421.  This blocks
direct-IP access and DNS rebinding.
5. Path probe check: traversal, backslashes, null bytes, dotfiles
(`.env`, `.git`), admin panels (`wp-admin`, `phpmyadmin`), scanners
(`actuator`, `cgi-bin`, `server-status`, `openapi.json`, `docs`, `redoc`)
get 403 and the client is isolated.
6. Size check: `Content-Length` above `NIBLIT_PORT_MAX_BODY` (default 25 MB)
gets 413.
7. Injection scan: the decoded request line (`METHOD path?query`) goes
through InputGuard (SSRF ignored at this layer).  Risk 0.8 or more gets 403
and isolates the client.
8. Prompt surfaces (`/v1/inference/chat` by default): the JSON prompt text
(`text`, `prompt`, `input`, or `messages[].content`) goes through the same
chat gate as `/chat`.  A blocked prompt gets 307 to `/sandbox/chat`, or 429
when the adaptive firewall holds the client.
9. Clean request continues to the existing routes.  Chat routes keep their
own gate (`chat_security_membrane.py`), so the port gate does not scan their
text twice.

Isolation means the port refuses the client and the sandbox only records
the decoy messages.  It does not change Windows Firewall.  Loopback
clients (`127.0.0.1`, `::1`, `localhost`) are never isolated, so a local
probe cannot lock out local tools.

## 2. Daily checks

In Niblit chat:

- `cyber status` shows membrane health and the `port_security` block
(requests seen, blocked total, threats by type, contained now, recent).
- `cyber ports` shows the port gate block alone.
- `cyber release <ip>` lifts an isolation hold and resets the adaptive
firewall block for that client.

## 3. Tuning switches

- `NIBLIT_PORT_GATE=off` -> gate passes every request (rollback).
- `NIBLIT_PORT_MAX_BODY` -> body limit in bytes.
- `NIBLIT_PORT_PROMPT_SURFACES` -> comma list of prompt endpoints.
- `NIBLIT_PORT_ALLOWED_HOSTS` -> extra Host names.
- `NIBLIT_SANDBOX_TTL` -> isolation time in seconds (default 600).

## 4. Rollback

Remove the two lines that add `PortSecurityGateMiddleware` in `server.py`,
or set `NIBLIT_PORT_GATE=off` in the Core environment, then restart the
stack.  No data is migrated by the gate.

## 5. Proof

- Unit tests: `tests/test_port_security_gate.py`.
- Live probe from another source IP: `D:\NiblitAIOS\tmp\probe-port-gate-live.py`.
- Related suites: `tests/test_chat_security_membrane.py`,
`tests/test_defense_evolution_workflow.py`.

## 6. Out of scope for the gate step

- Ports 8794, 8795, 8797 and 8802-8805 are covered; see section 7.
- Loopback-only services 8791 Cloud, 8796 Desktop Commander, 8798 MCS, 8214
mobile and 8772 memory desk do not have this gate yet. Cloud runs from its own
repository and needs the same middleware module there.
- No automatic Windows Firewall rule is written.
- Traffic through the VPS door reaches Core through a proxy, so Core sees
the proxy address as the client.

## 7. Covered services (2026-12-15 22:35)

| Port | Service | Status |
|---|---|---|
| 8801 | Core | gate live (`server.py`) |
| 8794 | MCP gateway | gate live (`modules/mcp_gateway_app.py`) |
| 8795 | Gemini MCP edge | gate live (`integrations/niblit-gemini-mcp/gemini_edge_app.py`) |
| 8797 | Local model MCP edge | gate live (`integrations/local-model-mcp/local_model_edge_app.py`) |
| 8802-8805 | VPS MCP backends | gate live (same `modules/mcp_gateway_app.py`; restarted 22:31) |

Loopback-only services (8791 Cloud, 8796 Desktop Commander, 8798 MCS, 8214 mobile, 8772 memory desk) do not have the gate yet. Cloud runs from its own repository, so it needs the same middleware module there.

Proof: `D:\NiblitAIOS\tmp\probe-edge-gates-live.py` shows for every covered port: clean /healthz 200, `/.env` 403, next health 403 isolated, bad Host 421. `/mcp` without a token still returns 401. Tailnet Host headers are allowed.

Note: traffic through the VPS door arrives from the proxy address, so Core sees the proxy as the client. One attacker through the proxy can isolate that proxy address for 10 minutes. Fixing that needs client-IP forwarding from the proxy, which is not built.
