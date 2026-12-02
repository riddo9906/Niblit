# R26 Repository Preservation Matrix (Gate 0/1)

This records what was preserved and exactly what was touched. No forbidden Git
operation was used anywhere: no `reset`, `clean`, `stash`, `checkout`,
`restore`, `add`/stage, commit, push or deploy.

## Pre-existing work status (captured before any edit)

| Repository | Dirty entries | Unstaged | Untracked | Status |
|---|---|---|---|---|
| D:/NiblitAIOS/repositories/Niblit | 106 | 26 | 98 | preserved |
| C:/Users/Riyaad/Documents/GitHub/Niblit | 85 | 34 | 85 | untouched |
| D:/NiblitAIOS/repositories/niblit-cloud-server | 25 | 11 | 18 | untouched |
| C:/Users/Riyaad/Documents/GitHub/Niblit-cloud-server | 51 | 14 | 119 | untouched |
| D:/NiblitAIOS/repositories/niblit-ui | 8 | 4 | 3 | untouched (older copy) |
| C:/Users/Riyaad/Documents/GitHub/niblit-ui | 44 | 14 | 31 | untouched (UI source of record) |
| C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos | 17 | 3 | 25 | untouched |
| C:/Users/Riyaad/Documents/GitHub/freqtrade | 0 | 0 | 0 | untouched |

## Files changed in this milestone

All changes are inside `D:/NiblitAIOS/repositories/Niblit` and all extend an
existing owner. Nothing was deleted, moved or overwritten from another tree.

| File | Change | Reason |
|---|---|---|
| `modules/llm_tool_loop.py` | planner `final` with no answer text now yields a dedicated no-tool answer turn instead of raising | Core `/chat` returned 502 `final planner action did not include an answer` |
| `server.py` | `_PROJECT_FILE_CUE` no longer matches the bare word "project" | ordinary conversation was hijacked into the forced-tool project-file analyst and 503'd |
| `modules/desktop_commander.py` | `tool_overview` accepts the dispatch argument mapping | `/desktop-commander/workspace` raised `TypeError` |
| `services/mt5_adapter/app.py` | `h_health` uses `_ensure_connected()` and reports a structured `error` | `/health` reported a false negative right after adapter start |
| `tests/test_llm_tool_loop.py` | +2 regression tests; 8 stale scripts aligned to the current grounded-final contract | tests encoded a pre-R25 three-call flow and exact-text assertions |
| `tests/test_desktop_commander_r22.py` | +1 regression test; window listing assertions restored to strict, plus a structural no-UIA test | R26-F06 |
| `modules/agent_task_engine.py` | **new**: durable task ledger, state machine, checkpoints, recovery | Gate 3 had no durable multi-step owner |
| `server.py` `/api/tasks*` | 5 routes: list/create/get/events/control | operator surface for the engine; steps run on the existing governed dispatcher |
| `tests/test_agent_task_engine.py` | **new**: 9 lifecycle/checkpoint/recovery tests | Gate 3 proof at unit level |
| `docs/architecture/R22_DESKTOP_COMMANDER_SECURITY.md` | listing source corrected to Win32 enumeration | the documented source no longer matched the code |
| `docs/R26_*.md` (5 files) | new audit/acceptance/blocker documents, updated for F06/F07 | Gate 0 deliverable |

New evidence directory: `D:/NiblitAIOS/r26-evidence/` (outside all repos), holding
`gate3-phase1.log`, `gate3-phase2.log`, `gate3-task-id.txt`, the chat acceptance
JSON, pytest basetemps and the MT5 restart log.

One workflow artifact was created by the live Gate 3 task itself, through the
governed `desktop.write_file` tool after an explicit approval:
`D:/NiblitAIOS/workspace/r26-agent-task-report.md` (71 bytes).

## Stale tests: what changed and why (full disclosure)

Eight tests in `tests/test_llm_tool_loop.py` failed **before** this milestone's
edits. Verified by reverting only the new hunks in a copy of the module and
re-running: the same eight failed there, and the two new tests failed too. So
the failures were pre-existing drift between the working-tree module (which
implements a dedicated grounded final turn and Core receipt blocks) and test
scripts written against the older three-call flow.

| Test | Old expectation | Current contract |
|---|---|---|
| `test_single_tool_turn_...` | planner's own prose is the answer; `stopped == "final_answer"` | grounded final turn; `stopped == "grounded_final_answer"`; Core receipts appended |
| `test_initial_required_tool_choice_...` | 2 Cloud calls | 3 (argument, planner, grounded answer) |
| `test_llm_tool_loop_enforces_mutation_permission` | 3 scripted responses | 4 (adds the grounded answer turn) |
| `test_continuation_preserves_...` | 3 scripted responses | 4 |
| `test_tool_calls_above_limit_rejected` | multi-call response reaches the count cap | renamed `test_multi_call_response_is_rejected_before_dispatch`: a turn must emit exactly one call, rejected before dispatch |
| `test_identical_call_repetition_...` | reply text equals the scripted string | starts with it; Core receipts are appended |
| `test_budget_exhausted_...` | reply text equals the scripted string | starts with it |
| `test_distinct_calls_...` | `stopped == "final_answer"` | `grounded_final_answer` |

No assertion was weakened to hide a defect: each change moves a test onto the
behaviour the owning module documents and the live system demonstrates.

One further finding, recorded not fixed: `MAX_TOOL_CALLS_PER_TURN` is now
unreachable from the LLM path because a turn must emit exactly one structured
call; the constant still governs the executor.
