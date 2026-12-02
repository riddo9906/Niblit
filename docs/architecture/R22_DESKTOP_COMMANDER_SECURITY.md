# R22 Desktop Commander — security policy, threat model and permission matrix

Implementation: `modules/desktop_commander.py` (policy + execution gateway),
`modules/desktop_commander_api.py` (Core HTTP surface),
`modules/core_tool_runtime.py` (shared registry registration).
Tests: `tests/test_desktop_commander_r22.py`.

## Boundary

| Scope | Rule |
| --- | --- |
| Read | User-accessible paths, subject to OS permissions. Sensitive locations (SSH keys, cloud credentials, browser profiles, token stores) are refused even for reads. |
| Write | Only inside the canonical workspace root. Everything else is denied. |
| Process | `desktop.run_command` only, allow-listed executables, cwd inside the workspace, no shell metacharacters. |

The root is `realpath(NIBLIT_WORKSPACE_ROOT)` or `realpath(<NIBLIT_DATA_DIR>/workspace)`,
created if missing. No component may substitute a different root per request.

## Enforcement sequence (every operation)

1. Resolve tool id against the fixed catalogue; unknown ids are refused.
2. Validate the input schema (`additionalProperties: false`).
3. Canonicalise the requested path (`realpath`, plus parent canonicalisation for
   a path that does not exist yet).
4. Refuse `..` traversal, UNC (`\\host\share`), device (`\\.\`, `CON`, `NUL`),
   relative paths without a root and non-absolute drive-relative forms.
5. Resolve junctions/symlinks through `realpath`; verify the resolved target is
   inside the workspace for writes.
6. Refuse sensitive paths for both read and write.
7. Apply the approval policy; write and process tools require authorization.
8. Execute; then verify output (size, digest, existence) before reporting.
9. Append an audit record (tool, decision, reason, resolved path, outcome).

A string-prefix check is not used. `realpath` is the platform canonicaliser on
Windows and resolves reparse points; the resolved path is what the policy and
the operation both use. Time-of-check/time-of-use is reduced by re-validating
the resolved target immediately before the write, but this is not claimed as a
complete TOCTOU defence.

## Threat model

| Threat | Control | Evidence |
| --- | --- | --- |
| Path traversal to a system directory | canonicalisation + containment | `test_write_outside_workspace_is_denied_and_nothing_is_written`, `test_traversal_cannot_escape_workspace` |
| Junction / symlink escape | `realpath` of target | `test_symlink_directory_cannot_escape_workspace` (skipped when the OS refuses symlink creation) |
| Device / relative destination | explicit pattern refusal | `test_device_paths_are_refused`, `test_relative_paths_are_refused` |
| Silent overwrite of an existing external file | write containment | `test_write_outside_workspace_is_denied_and_nothing_is_written` |
| Command-based write bypass | cwd containment, allow-list, metacharacter refusal | `test_command_outside_workspace_is_denied`, `test_shell_metacharacters_are_denied` |
| Reading credentials | sensitive-path refusal | `test_sensitive_files_are_denied_even_for_reads` |
| Unapproved mutation | authorization gate shared with Command/Chat | `test_unapproved_write_executes_nothing`; live `/api/commands/execute` returned `authorization_required` |
| Audit repudiation | append-only JSONL audit with outcome and reason | `test_every_decision_is_audited` |

## Permission matrix (gateway tools)

| Tool | Class | Approval | Write scope |
| --- | --- | --- | --- |
| `desktop.get_overview` | read | no | — |
| `desktop.list_files` | read | no | — |
| `desktop.read_file` | read | no | — |
| `desktop.file_metadata` | read | no | — |
| `desktop.search_files` | read | no | — |
| `desktop.inspect_repository` | read | no | — |
| `desktop.list_processes` | read | no | — |
| `desktop.list_windows` | read (Win32 enumeration) | no | — |
| `desktop.inspect_window` | read (UIA) | no | — |
| `desktop.verify_output` | read | no | — |
| `desktop.write_file` | write | yes | workspace only |
| `desktop.edit_file` | write | yes | workspace only |
| `desktop.create_directory` | write | yes | workspace only |
| `desktop.run_command` | process | yes | workspace cwd, allow-listed binary |

## UI Automation observation (read-only)

`desktop.inspect_window` reads the Windows UI Automation tree: control types,
names, automation ids, process ids, handles and visible text.
`desktop.list_windows` enumerates top-level windows with the OS enumerator
(`EnumWindows`) and fetches each title with `SendMessageTimeoutW` plus
`SMTO_ABORTIFHUNG` (60 ms), because UIA's cross-process root walk exceeded the
tool's whole observation budget on a host with an unresponsive window (R26-B04:
measured >20 s before, 17 ms after, with 21 real windows). They call `GetValuePattern`/`GetTextPattern`
read accessors only — no pattern is invoked, no key or pointer input is sent,
and password fields (`IsPassword`) are skipped. If the client library is
missing or the platform is not Windows the tool returns `uia_unavailable`.

All UIA work is marshalled to one dedicated COM-initialised thread. Using
UI Automation objects from arbitrary threadpool threads caused
`RPC_E_DISCONNECTED` (0x80010108) followed by a native access violation that
killed Core; five sequential gateway executions now complete with no fatal
exception recorded.

## Known gaps

- No screenshot capture, UI navigation or interaction.
- No delete, move, rename or copy operation exists; therefore no policy for them
  is claimed. Their absence is the control.
- Command execution is allow-listed rather than sandboxed; an approved command
  runs with the user's OS rights inside the workspace cwd. The gateway cannot
  guarantee that an allow-listed binary never writes outside the workspace if
  that binary is itself malicious. The allow-list today is
  `git, python, python3, pytest, node, npm, npx, cargo, rustc, uv`; `git` and
  `npm` can write to their own directories (`.git`, caches), which is accepted
  for repository inspection but is not a hermetic sandbox.
- Audit records are local JSONL, not tamper-evident and not exported to OTel.
