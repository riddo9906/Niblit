# ADR-0007 — The EXE starts one Core process

## Status

Proposed. 2026-12-13.

## Context

The packaged desktop entry is `main.py` (`niblit.spec`, console build;
`scripts/Start-Niblit-Desktop.cmd` runs `niblit.exe`). On boot it starts Cloud
(and Lean when frozen) as managed repositories through
`modules/multi_repo_orchestrator.py` (`main.py:582-593`) and waits up to 30 s
for them (`main.py:645-651`). The end state requires one process that loads the
sub-modules in-process. `module_loader.py` already handles the frozen case
(`module_loader.py:43-49`).

## Decision

- When `NIBLIT_KERNEL_INPROCESS=1`, `main.py` registers Cloud, Lean, paper
  trading, memory, desktop and the UI transport as in-process modules and does
  not spawn them.
- The 30 s wait becomes a wait for module `active`, same budget, same
  `degraded` outcome.
- `niblit.spec` adds the new packages to `hiddenimports`.
- The EXE starts exactly one Core process. MT5 adapter (8793) and llama.cpp are
  started by policy, not by Core, and are declared as external dependencies in
  `kernel.health`.

## Consequence

- Easy: one process to supervise, one log, one shutdown.
- Easy: no inter-process race at boot.
- Harder: a module crash can take Core down. The loader must isolate failures
  and mark `degraded`.
- Watch: boot time inside 120 s; the frozen build on a clean machine; the
  number of Niblit-owned processes after start.
- Not decided: whether the installer changes. P6 ships the same installer with
  a new EXE.

## Alternatives considered

- Keep spawning and hide it behind a supervisor. Rejected: the plan requires
  one process, and two authorities would remain.
- Move to 3.10 to absorb MT5. Rejected: a runtime downgrade for one wheel.

## Links

`00-AUDIT.md` F8. `04-PLAN.md` P6. `niblit.spec`, `main.py:582-687`.
