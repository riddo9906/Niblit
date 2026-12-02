# MCP surface activation pre-flight

Status: 2026-12-01. Applies to `modules/mcp_servers/niblit_gateway_server.py`,
`modules/mcp_desktop_tools.py`, `config/external_exposure.json` and the
`integrations/niblit-gemini-mcp` profile.

Nothing here requires a live restart. A rebuild or reload of the running Core
process, the MCP gateway or a Gemini session is a separate, explicitly
authorized operator action.

## 1. The three counts are different on purpose

| Surface | Tools | What it is |
| --- | --- | --- |
| Gemini profile (`gemini_edge_app`, `include_desktop_tools=False`) | **18** | 15 R27 live-captured + 3 R28 `niblit_security_audit_*` |
| Default gateway (`build_server()`) | **22** | the 18 plus 4 approval-gated desktop tools |
| `config/external_exposure.json` | **22** | exposure/authorization metadata for the same 22 names |

Do not call the 22-tool aggregate "the 18-tool Gemini surface". Do not call the
18-tool surface "the whole gateway".

## 2. Code-level pre-flight (no live process needed)

Run from `repositories/Niblit`:

```bash
python -m pytest tests/test_mcp_desktop_tools.py tests/test_mcp_gateway_hardening.py \
  tests/test_external_tool_surface_r27.py tests/test_external_integration_r27.py \
  tests/test_lean_analysis_capability.py -q --basetemp=runtime/<name>
python -m modules.mcp_desktop_tools status
```

`status` must print the four jail roots, each tool's `read_only`,
`approval_required`, `side_effect_level` and `audit_recorded`, the 11
`command_profiles`, and the `denied_arguments` / `path_valued_flags` lists.

Assert in the output:

1. `desktop_list_dir` and `desktop_read_file` are `NONE` + `approval_required: false`.
2. `desktop_write_file` is `WORKSPACE_MUTATION`, `desktop_run_bounded_command` is
   `PROCESS_EXEC`, both `approval_required: true`.
3. `command_id` enum has exactly 11 entries; there is no `command`, `executable`
   or `shell` parameter.
4. `python_script` refuses two arguments (`too_many_arguments`).
5. `rg`/`git_diff` refuse helper-executing flags (`argument_denied`) and operands
   outside the roots (`argument_outside_jail`).
6. A write or run without a minted `approval_id` writes/executes nothing.
7. `gemini.collaborator` is denied `role_not_permitted` for both mutation tools,
   with the denial audited and no dispatch.

## 3. Connector pre-flight

From `integrations/niblit-gemini-mcp`:

```bash
.venv/Scripts/python.exe -m unittest discover -s tests -v
```

Confirms the edge builds `build_http_app(..., include_desktop_tools=False)`:
18 tools, no desktop tool registered, `IsFinder`-style registration raising
loudly if the SDK registry ever stops being a mutable mapping.

## 4. OAuth / gateway pre-flight

Covered by `tests/test_mcp_gateway_hardening.py` and
`tests/test_external_integration_r27.py`:

- issuer `http://127.0.0.1:8794`, audience `niblit-mcp-gateway`;
- `niblit.tasks.create` rejects an unregistered step capability;
- W3C `traceparent`/`tracestate` are captured and bounded, and never authorize;
- both the success path and `403 role_not_permitted` record an audit row
  (`audit_recorded: true`, `authorization_outcome: "denied"`).

## 5. Controlled live activation (operator-authorized only)

Only after §2–§4 pass, and only with explicit approval to restart:

1. Mint nothing yet. Confirm the operator will mint approvals per call:
   `python -m modules.mcp_desktop_tools mint desktop_write_file --ttl 600`.
2. Restart Core / the gateway **only if the operator asks**, then
   `GET /healthz` until `status: ok`.
3. Re-connect Gemini and sync schemas; `tools/list` must show 18 names.
4. One read-only call (`niblit_system_status`), then one denial check
   (a desktop tool name must be absent, not merely refused).
5. Record principal id, scope, tool count and audit correlation. Label evidence
   "live" only if a real authenticated call succeeded.

Never log approval ids, tokens or the consent code.
