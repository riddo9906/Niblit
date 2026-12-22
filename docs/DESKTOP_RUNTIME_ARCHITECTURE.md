# Desktop runtime connections

The integrated folder contains four repository products. Launch Core with
`Start-Niblit-Testing.cmd`; the standalone UI installer does not include them all.

| Product | Role | Desktop boundary |
| --- | --- | --- |
| Niblit Core | Governs commands, memory, cognitive processing, service ownership and execution | Core API on loopback port 8801 and runtime WebSocket |
| niblit-ui | Presents conversations, files, commands, configuration and subsystem state | Calls Core; it does not manufacture subsystem health |
| niblit-cloud-server | Owns model discovery and inference execution | Core-owned inference proxy to loopback port 8791 |
| niblit-lean-algos | Provides deterministic analysis; Core owns trading runtime state and validation | Packaged Core HTTP client to loopback port 8100 |

### Model list routes (one shared schema)

The executable model list has one contract, `niblit.model-list/1`
(`contracts/niblit.model-list-1.schema.json`), and one builder in `server.py`.

| Route | Role |
| --- | --- |
| `GET /v1/inference/models` | Canonical model list. |
| `GET /api/models` | Thin alias to the same handler, builder and schema. |

Other model routes report different facts and keep their own schemas:
`GET /api/models/providers` (`niblit.model-providers/1`),
`GET /api/v1/models` (native registry), `GET /control/models` (local GGUF file
inventory) and `GET /api/models/native` (composite Niblit profile). Cloud's
upstream list is `GET /v1/models` on port 8791.

The UI Models page (`niblit-ui`, route `/models`) reads its model list from
Core's canonical `GET /v1/inference/models` contract and validates
`niblit.model-list/1` in the UI. It does not call Cloud's `/v1/models` for the
list. The page still calls Core `/control/models` for local GGUF file actions
and role assignment, and Core `/api/v1/models` through the native LLM panel;
those routes keep their own contracts.

Core starts the packaged runtime dependencies early, waits for deferred Core
initialization, verifies readiness, starts its API, waits for Cloud and the
required Lean runtime, then opens the desktop. Healthy existing sidecars can be
attached without pretending to own their processes. The frozen runtime resolves
components beside its executable and does not require a developer checkout.

Core's runtime manager and the UI runtime use explicit bridges to the module
event bus. These remain distinct objects; shared concepts or a window opening
are not evidence that a bridge is active. The Architecture view reports actual
bus identities, bridge flags, persistent memory, repository discovery, process
supervision, Cloud reachability and Lean readiness. Failed checks stay visible.

The memory desk ledger on 8772 owns canonical memory, exposed by one API
(`modules.memory_api.MemoryStoreAPI`). Legacy KnowledgeDB JSON/SQLite files are
compatibility snapshots; `llm_chat_history.sqlite` stores paired UI conversation
transcript only. The default Runtime chat follows Core's processing and memory
policy; direct Model chat is a separate inference view and is not evidence that a
fact was promoted to canonical memory. See `MEMORY_STRUCTURE.md` for ownership.

Original commands are discovered from the live registry and packaged CLI source.
Only commands bound into the governed execution registry can be prepared in the
UI. Execution uses the same validation, availability and permission checks as
the model tool loop. Operator-only and unavailable entries remain discoverable
without being falsely labelled executable.

Testing starts in paper/observe mode. An operator can enable simulated orders in
Trading. Core sends intents to the separate Lean runtime; that runtime owns
validation, risk, idempotency, paper accounting and execution records. Its owned
Freqtrade worker supplies strategy signals over explicitly recorded candles.
The worker never places orders. Cloud optionally supplies a local-model
*reasoning proposal* about an eligible Core assessment. A proposal is evidence,
not approval: it can withdraw the decision (ABSTAIN) and can never create,
enlarge or approve one. Core's producer validates the document against
`contracts/market_reasoning_proposal.schema.json` before reading it, and a
configured-but-unreachable advisor abstains rather than being ignored.

Replay cursor/pending acknowledgements and paper account state survive restart.
Cash is reserved on entry; exit releases it and records fees and realized net
PnL. Live exchange execution is not enabled by this operator profile. The UI
submits requests through Core and displays backend outcomes; it owns no ledger.

Remote providers,
external vector stores and other optional services require their own available
configuration; their absence must not be hidden by the UI.
