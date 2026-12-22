# ADR-0002 — One named pipe, one method, behind a flag

## Status

Proposed. 2026-12-13.

## Context

Core reaches its own capabilities through loopback HTTP with four different
credential styles (`00-AUDIT.md` F2, F6). The end state needs one typed call
contract (`01-IPC-CONTRACT.md`). A big-bang switch would put every capability
at risk at once.

`kernel/` already exists with an in-memory `IPCBus` and a `SyscallDispatcher`,
but nothing imports it (`00-AUDIT.md` F11). `modules/platform_compat.py`
already chooses AF_UNIX with a TCP fallback.

## Decision

Add the smallest possible typed path:

- `kernel/envelope.py` — envelope and error types from
  `01-IPC-CONTRACT.md` §2-3.
- `kernel/ipc_server.py` — named pipe `\\.\pipe\niblit-core`, `authkey` from
  `secrets/ipc.key`, 4 MiB frames, deadline enforcement.
- Exactly one method in this phase: `memory.search`, calling the existing
  `runtime_memory().gateway.retrieve(...)` (the code at `server.py:3200`).
- Off by default. `NIBLIT_KERNEL_IPC=1` enables it.
- The HTTP route keeps working unchanged.

## Consequence

- Easy: the contract is proven on a read-only call with no authority.
- Easy: rollback is a flag and two deleted files.
- Harder: a second code path exists during the phase; the parity test is the
  only thing keeping them equal.
- Watch: the 503 defect on `/api/memory/search` stays visible. This ADR does
  not fix it.
- Not decided: whether the pipe replaces HTTP for `memory.search`. That is P5.

## Alternatives considered

- Localhost TCP with a token. Rejected: adds no port only if we reuse 8801, and
  then the call is HTTP again.
- AF_UNIX only. Rejected on Windows: the pipe is native, ACL-aware and reports
  the peer process.
- Use the existing `IPCBus`. Rejected for cross-process calls: it is in-memory
  thread queues, not a transport.

## Links

`01-IPC-CONTRACT.md` §5. `04-PLAN.md` P1. `tests/test_kernel_ipc_memory_search.py`.
