# Mandatory architecture and engineering doctrine

Before proposing or changing Niblit architecture, source code, integrations, model infrastructure, trading systems or OS components, read and obey `docs/architecture/NIBLIT_ENGINEERING_DOCTRINE.md`. This is a strict project-wide design constraint. Research and follow the real engineering discipline, official documentation, specifications, standards and supported interfaces for the capability being built. Implement the actual logical integration and verify it with evidence. Do not substitute monkey patches, superficial workarounds, compatibility shims, stubs or simulations for correct engineering or represent them as complete. Temporary exceptions must be isolated, explicitly non-production, justified by a documented blocker, assigned a removal condition and fail-closed where required. Preserve existing work and report blockers honestly. The directive defines the intended architecture; it does not certify existing code as complete.

# Niblit product direction

Riyaad reaffirmed on 2026-10-28 that Niblit's UI must be a programmer's toolbox, with Niblit itself as an integrated tool that can learn, grow and perform useful work on the PC.

Riyaad also grants creative implementation freedom within Niblit's authorized scope. Make logical, evidence-based design choices without asking about routine details. Prefer adaptable contracts, observable outcomes, recovery paths and tested increments; do not promise that untested changes will succeed in every future environment.

- Centre developer workflows: project files, code, commands, tests, debugging, runtime management and source-grounded assistance.
- The trading tab must reflect actual timestamped market state and support interaction through the authoritative trading backend. Explicitly distinguish replay, paper, dry-run and live data/execution; never relabel historical replay as live market access.
- Use a hybrid, capability-driven market manager rather than hard-coding one broker as the complete architecture. Discover and register supported environments/adapters with identity, capabilities, health, freshness and outcome evidence. Apply the same extensible manager contract to Niblit's respective subsystems. Registration is not proof of authenticated connectivity or execution permission.
- Connect the UI to the same authoritative Core instance and its Cloud inference, Lean-algos and Freqtrade bridges. A visible UI or live process is not proof that requests work.
- Keep learning and growth inspectable: memory, knowledge, feedback, demonstrated abilities and actual outcomes. Do not present saved feedback as automatic model training or simulated status as live runtime health.
- Preserve the user's manual/observe/paper versus live-execution configuration. Boot and connectivity repairs must not enable financial execution.
- Verify UI-to-Core responses and Core-to-Cloud inference, including with live telemetry connected. Boot-only or isolated Cloud health tests do not cover the full user experience.

The parent workspace AGENTS.md records the user's standing preference for autonomous routine work. Existing uncommitted work in these repositories must be preserved.

## OpenAI testing budget

On 2026-10-28 Riyaad set OPENAI_MODEL to gpt-6-astra. On 2026-11-28 he retired that model because it spends money: never use it again. It is now blocked in `modules/openai_budget.py`, `modules/openai_adapter.py` and `modules/steward_agent.py`, and removed from the advertised model list, so even a leftover environment variable or saved agent definition cannot send a billable request. Use local GGUF models for routine work; gpt-4o-mini is the fallback only when remote inference is explicitly needed. Never buy credits on the user's behalf.

## Cross-layer contracts and Layer 8 invariants

These are mandatory architecture constraints for every Core, Cloud, Lean, UI,
Android, MCP, agent, desktop-control and trading change:

- One `trace_id` per user turn. Propagate it through L2/L4/L6/L7, provider
  calls, tool results, audit events and failure records. Do not mint unrelated
  trace identities for work belonging to the same turn.
- One prompt/context assembler. Serving and training-data generation must use
  the same canonical assembly function and versioned contract.
- One governed executor for side effects. Core remains the mutation authority;
  every tool, desktop, shell, filesystem, task, learning and trading mutation
  must pass the Layer 8 policy decision point before the Layer 6 executor.
  MCP, CLI, UI, mobile and autonomous agents are transports/proposers, not
  alternate execution authorities.
- One approval authority. Approval must bind the subject, exact canonical
  arguments/target digest, tool, workspace/resource, expiry, human approver and
  channel; it is single-use. A model, agent or external collaborator cannot
  approve its own action. A boolean permission flag is not an action approval.
- One memory API and canonical memory authority. Every record retains
  provenance; deletion must reconcile canonical records, vectors and graph
  edges. Search projections do not become competing truth stores.
- One versioned API schema. Desktop, web, CLI and phone clients should be
  generated from or validated against the same contract.
- Policy is versioned data and has a replayable decision matrix. Default deny:
  an unlisted tool, scope, model, provider or endpoint is not executable.
  Caller-supplied role/scope/governance claims are never authoritative.
- Every decision and side effect is attributable and audited. If required
  audit admission fails, the side effect does not proceed. Redact secrets,
  bearer credentials, private keys and sensitive home-path details from logs,
  traces, errors and artifacts.
- Unapproved destructive actions are impossible. Workspace writes remain
  inside the Core-resolved approved workspace; process execution uses a
  server-side command-id allowlist; secrets are never readable by agents.
- Paper/dry-run is the trading default at boot. Live trading remains denied
  unless the dedicated trading policy, per-order/daily-loss limits, human
  approval, broker boundary and independent kill switch have all passed
  their own acceptance tests.
- An unhealthy provider is excluded from routing rather than selected as a
  best-effort fallback. Health, capability, identity and freshness are
  separate facts and must be reported separately.

These invariants describe the required architecture; their presence here does
not certify that every current runtime path already enforces them. Any gap
must be recorded with source evidence and closed through incremental,
regression-tested integration rather than a parallel authority or silent
fallback.
