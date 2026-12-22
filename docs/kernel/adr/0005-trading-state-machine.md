# ADR-0005 — Trading joins the kernel state machine, and gains a daily cap

## Status

Proposed. 2026-12-13.

## Context

Trading safety is correct but spread across four files with four vocabularies
(`02-STATE-MACHINE.md` §1). Approval is digest-bound and single use
(`modules/approval_authority.py`), the intent lifecycle revalidates before
sending (`modules/venue_desk.py:540-620`), and the live path caps volume at
0.01 and open positions at 1 (`modules/mt5_live_orders.py:32-35`).

Two gaps are measured:

1. There is no one-order-per-day rule anywhere in `modules/`
   (`00-AUDIT.md` F9). The brief treats it as existing. It is not.
2. The live cap and the demo session cap are different limits
   (`0.01` vs `0.10`, `1` vs `5`) and must not be merged (`00-AUDIT.md` F10).

The MT5 adapter must stay a separate process: Core runs Python 3.14 and the
`MetaTrader5` wheel needs 3.10.

## Decision

- Move `venue.account`, `venue.positions`, `venue.intent.propose` and
  `venue.intent.execute` onto the pipe (P4).
- Put the intent, approval and action lifecycle under one state machine
  (`02-STATE-MACHINE.md`), with one append-only trace table.
- Keep the existing SQLite tables as the durable record.
- Add G3: at most one live order per UTC day per live account, default 1,
  visible at `kernel.health.guardrails.daily_order_count`, enforced at
  `action.authorized` and re-checked at `dispatching`.
- Keep the MT5 adapter at 8793 with its peer-PID check.

## Consequence

- Easy: one answer to "may this order go".
- Easy: a refused order is as auditable as an accepted one.
- Harder: the state machine becomes a shared dependency; a bug in it stops
  trading. It must fail closed.
- Watch: `kernel.transition.refused` rate; the daily counter after restart;
  clock changes at UTC midnight.
- New behaviour: G3 changes what the system allows. It must be announced to the
  operator, not slipped in.
- Not decided: close-then-open within one day. G3 counts orders, not positions.

## Alternatives considered

- Add G3 inside `venue_desk` only. Rejected: the demo path would keep its own
  count and the live path would drift again.
- Move MT5 in-process. Rejected: kills the 3.10 wheel boundary.

## Links

`02-STATE-MACHINE.md` §6. `04-PLAN.md` P4. `tests/test_daily_order_cap.py`,
`tests/test_kernel_state_machine.py`, `tests/test_joint_trading_safety.py`.
