# R27 package and end-to-end verification report

Build ID: **r27-mcp-20261129-01**

Status: **Build and end-to-end verification pending.** This report must be updated only with evidence from the actual packaged bundle and runtime.

## Candidate location

`D:\NiblitAIOS\releases\candidates\r27-mcp-20261129-01\niblit`

## Required verification

- [ ] Core executable and offline release preflight
- [ ] Tauri UI process launched by Core's primary desktop launcher
- [ ] Animated boot logo and **View boot log** control visibly present
- [ ] UI remains open after boot; Core remains alive until UI closes
- [ ] Packaged Cloud starts on 8795 and uses the bundled llama-server runtime
- [ ] Real local GGUF completion from Qwen2.5-Coder-3B
- [ ] Packaged Lean analysis API starts on 8796 and returns health
- [ ] Lean paper runtime and Freqtrade replay worker healthy
- [ ] MCP gateway starts on 8895 and reaches Core
- [ ] Read-only MCP tool call and policy refusal test
- [ ] Graceful shutdown closes only candidate-owned processes
- [ ] Existing development services and Qdrant remain unaffected

## Evidence

Record actual command output, test counts, service responses, process IDs, artifact hashes and log paths here. Do not mark an item complete based on a source-code check or an offline preflight alone.
