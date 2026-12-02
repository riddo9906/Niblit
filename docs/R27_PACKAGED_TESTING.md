# R27 packaged Windows test candidate

Build ID: **r27-mcp-20261129-01**

This is a local, one-folder test bundle, not an installer or public deployment. The release manifest records the source revisions, dirty-worktree fingerprints and hashes of the principal binaries.

## Start

Double-click:

```text
Start-Niblit-R27-Testing.cmd
```

Or run from PowerShell:

```powershell
.\Start-Niblit-R27-Testing.ps1
```

The launcher creates a fresh, isolated profile under:

```text
%LOCALAPPDATA%\Niblit\testing-r27-mcp-20261129-01
```

It refuses to reuse an existing profile or occupied candidate ports. Use the packaged launcher rather than starting `niblit.exe` or `niblit-ui.exe` separately. The Core primary desktop launcher creates the authenticated desktop binding, starts the Tauri UI and waits for the UI process to close. This is the supported startup lifecycle; the old `--serve` plus separately launched UI path is not used.

## Included components

- Niblit Core and Tauri desktop UI, including the animated boot logo and **View boot log** control
- Packaged Cloud inference service and the native `llama-server.exe` runtime
- Lean quantitative algorithms/paper runtime
- Packaged, evidence-only Lean analysis API
- Freqtrade historical replay worker and recorded BTC/ETH data
- Packaged Streamable HTTP MCP gateway
- External-principal and exposure policies, release preflight, release manifest and test launch/stop scripts

The GGUF model weights are not copied into the release. The test profile uses the local model directory at `D:\models`, with `qwen2.5-coder-3b` as the default model. The launcher checks for `qwen2.5-coder-3b-instruct-q4_k_m.gguf` before startup and performs a real local inference smoke test after the services are ready.

## Candidate runtime topology

| Component | Local endpoint | Owner |
|---|---|---|
| Core REST / desktop API | `http://127.0.0.1:5010` | Candidate Core |
| Paper trading API | `http://127.0.0.1:8111` | Core-managed Lean runtime |
| Strategy / replay worker | `http://127.0.0.1:8151` | Core-managed Freqtrade worker |
| Packaged Cloud inference | `http://127.0.0.1:8795` | Core desktop launcher |
| Packaged Lean analysis | `http://127.0.0.1:8796` | Test launcher |
| MCP Streamable HTTP | `http://127.0.0.1:8895/mcp` | Test launcher |

These candidate ports are deliberately separate from the existing development services (Core 8801, MCP gateway 8794, Cloud 8791 and Lean analysis 8792). The candidate must not take over or stop those existing services.

## First-run UI checks

1. Confirm the Niblit animated boot/loading mark appears.
2. Confirm the boot progress screen is visible and wait for its live checks.
3. Open **View boot log** from the boot screen.
4. Confirm the boot log opens and displays the candidate's Core startup events.
5. Continue into the desktop; verify the header's **Boot log** action can reopen diagnostics.
6. Test Chat, model selection, Capabilities, Market Desk and System Inspector.
7. Compare the UI's Core, Cloud, Lean and execution states with the health endpoints above.

The UI boot assets are checked during the build for the visible **View boot log** label, boot-logo and boot-overlay markers, and animation CSS. The packaged launch path supplies the desktop identity binding; the UI is not started as an independent unbound process.

## Local LLM check

- Backend: packaged `llama-server` (Vulkan-capable runtime)
- Model ID: `qwen2.5-coder-3b`
- Model file: `D:\models\qwen2.5-coder-3b-instruct-q4_k_m.gguf`
- Model weights remain in the user's model directory and are not duplicated into the release bundle.

The launcher sends a deterministic local chat-completion smoke test. A failed inference test is reported in `processes.json` and the healthy UI/runtime is left running for diagnosis; it is not reported as a successful LLM test.

## Safety profile

- Trading backend: paper
- Trading mode: observe
- Order execution: disabled
- Freqtrade execution: disabled; historical replay only
- MetaTrader 5 adapter: disabled
- Qdrant: read-only
- Memory Laboratory: disabled
- Chat history, memory, traces, paper account and execution database: isolated in the candidate test profile

No broker connection or live order is made by the test launcher. Do not enable execution as part of this package test.

## MCP / Freebuff test

The local gateway is loopback-only at **http://127.0.0.1:8895/mcp** and requires a signed bearer token.

Create a short-lived token in a separate PowerShell window:

```powershell
.\New-Niblit-R27-TestToken.ps1 -Principal freebuff.agent
```

The token is copied to the clipboard and expires after 15 minutes. The default `freebuff.agent` principal is read-only. The `freebuff.engineering_operator` principal is separate and remains subject to Niblit's approval and audit gates; it cannot approve its own work.

Connect Freebuff only to the local Streamable HTTP endpoint. Do not publish the endpoint or token outside the local machine. The ChatGPT custom connector is not enabled by this local test candidate; it requires a suitable public HTTPS origin and standards-compliant OAuth authorization flow.

## Stop

Run:

```powershell
.\Stop-Niblit-R27-Testing.ps1
```

The stop script closes the Tauri window first. Core then shuts down its owned Cloud, Lean trading and Freqtrade children. The stop script then requests graceful shutdown of the packaged Lean analysis and MCP gateway processes. It targets only PIDs whose executable paths are inside this candidate bundle.

If a process remains, the script reports it without force-killing. Use `-Force` only if you explicitly accept terminating those candidate-owned processes:

```powershell
.\Stop-Niblit-R27-Testing.ps1 -Force
```

The existing development Core/Cloud/Lean/MCP services and Qdrant are not targeted. The isolated test profile and logs are preserved.

## Evidence and diagnostics

- `release-preflight.json`: offline package/component preflight
- `release-manifest.json`: build ID, source revisions, dirty-worktree fingerprints and SHA-256 hashes
- `processes.json`: candidate process IDs, endpoints, safety profile and LLM smoke-test result
- `%LOCALAPPDATA%\Niblit\testing-r27-mcp-20261129-01\logs`: Core, Lean analysis and MCP gateway logs
- `%LOCALAPPDATA%\Niblit\testing-r27-mcp-20261129-01\traces`: isolated trace output

A successful offline preflight confirms package presence and importability; it does not by itself prove UI, inference, MCP or shutdown behavior. Those are verified separately during the end-to-end test.
