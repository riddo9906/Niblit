# ADR-0006 — Seven MCP listeners become one, plus deployment topology

## Status

Proposed. 2026-12-13.

## Context

`modules/mcp_gateway_app.py` runs as 8794, 8795, 8797 and 8802-8805
(`00-AUDIT.md` F1). All of them are transport; every tool call is forwarded to
Core's governed external boundary. Three of them run from other trees with
`PYTHONPATH` pointing back at the Niblit repo.

The mobile gateway and client portal are already one process (PID 6320) that
Core does not own.

## Decision

- Serve the mobile gateway and portal inside Core. 8214 and 8768 stop being
  separate listeners.
- Keep **one** loopback MCP listener on 8794 for remote clients.
- Remove 8795, 8797 and 8802-8805 from the default local start set.
- The VPS deployment keeps its primary/backup pair as deployment topology
  (`config/runtime.r23.json` `vps_mcp`). That is not a local port decision.
- OAuth/JWT verification stays in `modules/external_identity.py`. Core remains
  the only authority.

## Consequence

- Easy: one place to inspect external traffic locally.
- Easy: no duplicate gateway code on the machine.
- Harder: the tunnel profile must map to 8794 and the VPS pair explicitly; an
  operator who relied on 8797 by number must be told.
- Watch: per-client profile routing (`chatgpt.user`, `gemini.collaborator`,
  `localmodel.agent`) must still be distinguishable on one listener.
- Not decided: whether the MCP edge itself moves in-process. It cannot, while
  remote clients need an HTTP endpoint.

## Alternatives considered

- Keep all seven and call it deployment. Rejected: three of them exist only
  because no one removed them.
- One listener for everything including VPS. Rejected: a backup path needs a
  second socket on the VPS.

## Links

`00-AUDIT.md` §2.5, F1. `04-PLAN.md` P5.
`tests/test_transport_consolidation.py`.
