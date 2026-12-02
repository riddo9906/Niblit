# ADR 20261129B — Runtime supervisor contract and process identity hardening

**Status:** Implemented in the D: Core source tree; descriptor and negative-case verification passed. No service was started or stopped.

## Context

Niblit already had a descriptor-driven PowerShell supervisor, a dependency DAG,
managed/external ownership, health probes and PID records. The missing controls
were stronger descriptor validation, process identity beyond PID equality, and
safe behavior when an operator starts or stops only one service.

A PID can be reused. A process can listen on a service port without being the
process the supervisor launched. A dependent service can also remain healthy
while an operator stops one of its prerequisites.

## Decisions

1. **Preserve the existing supervisor.** `scripts/niblit-runtime.ps1` remains
   the lifecycle owner and `config/runtime.r23.json` remains its descriptor.
   No parallel Python supervisor or new service registry is introduced.
2. **Add a read-only validation action.** `validate` checks dependency graph,
   service ownership kind, required boolean, loopback health URLs, unique
   ports, managed service blocks, directory/entrypoint existence, declared
   port/health contract equality, loopback bind host and bounded readiness
   timeout. It does not start or stop services.
3. **Strengthen process identity.** Each new managed process record includes
   identity schema version, PID, executable path, OS process creation timestamp,
   and SHA-256 of the process command line. Status and doctor require all these
   to match the actual listener process, preventing a reused PID or unrelated
   process from being reported as the managed service.
4. **Respect dependency preconditions.** Starting one service checks its
   declared direct prerequisites are ready first. It fails before launching the
   requested service if a prerequisite is unavailable.
5. **Protect active dependants.** Stopping or restarting one service is refused
   while any transitive dependent is healthy. Operators must stop dependants
   first or use the existing reverse-topological `stop all` operation.
6. **Keep managed/external ownership distinct.** External services are probed,
   not started or terminated by the supervisor.
7. **No automatic recovery loop yet.** This change does not introduce periodic
   restarts, auto-healing, or model/agent task replay. Those require an explicit
   reconciliation policy, restart budgets, backoff, operator controls and
   persistent task semantics.

## Verification

- PowerShell parser accepted the modified supervisor.
- Live descriptor `r23.3` passed `validate`; order:
  cloud → lean → mt5_adapter → lean_trading_runtime → qdrant → freqtrade
  → core → mcp_gateway → ui_dev.
- Eight isolated descriptor cases behaved as expected: valid accepted; cycle,
  duplicate port, non-loopback health URL, non-loopback bind, port/health
  mismatch, missing entrypoint and non-boolean `required` rejected.
- Current read-only status found the recorded PIDs (19008, 16172, 21500,
  12128, 22800) but no listeners or ready health endpoints on the configured
  Core/Cloud/Lean/trading/gateway ports. The new identity check therefore
  correctly does not report them as verified.
- No runtime service was started, stopped or restarted. No trade was placed.

## Migration note

Existing PID files are not sufficient for identity schema v2. A service started
under an older supervisor will remain unverified until it is intentionally
restarted under the updated supervisor. Do not delete old records or restart
services merely to clear this status; schedule a controlled operator-approved
maintenance window.

## Follow-on

- Add supervisor contract tests for single-service dependency guards.
- Add readiness semantics beyond HTTP 2xx where services expose structured
  readiness states.
- Integrate Cloud, Core, Lean and model-worker health into a single runtime
  status contract with trace/correlation identifiers.
- Add an explicit reconciliation controller only after failure budgets,
  restart policy, circuit breakers and task recovery semantics are specified.
