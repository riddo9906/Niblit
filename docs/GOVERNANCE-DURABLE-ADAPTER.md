# Niblit Core Durable Governance Adapter

## Status

The adapter is implemented as an opt-in, testable bridge. It is not imported by
Core startup, the MCP gateway, the tool runtime, or the running Core process.
Importing the module does not open SQLite, issue approvals, create services, or
change runtime configuration.

## Authority and data flow

```text
Human operator confirmation in Core-owned UI
                 |
                 v
modules.approval_authority.issue_approval
                 |
                 | Core approval id + digest-bound metadata
                 v
CoreDurableGovernanceAdapter.record_operator_approval
                 |
                 v
D:\NiblitAIOS\data\governed-workflows\governed-ledger.sqlite3
  - hashed Core approval reference (never raw bearer id)
  - mirrored approval payload and expiry
  - append-only SHA-256 audit chain
                 |
                 v
CoreDurableGovernanceAdapter.consume_approval
                 |
                 +--> Core approval_authority.consume_approval (first)
                 |
                 +--> durable ledger single-use consumption (second)
                 |
                 v
Caller may continue only if both checks succeed
```

Core remains the only issuer and policy authority. The adapter has no approval
minting method. Mirroring requires `operator_confirmed=True` and the exact
issuer channel `core_operator_ui`; external/MCP requests, including
`niblit.approve`, cannot self-approve through this adapter.

The Core approval is consumed before the durable mirror. If durable consumption
fails after Core consumption, the adapter fails closed; the approval is not
reusable and the requested operation must not proceed. The two stores are not a
single distributed transaction. The durable ledger stores only a SHA-256
reference to the Core bearer approval id, not the raw id. Mirror insertion is
insert-only (create_approval); a repeated mirror attempt cannot reset a
consumed record back to pending. The Core action digest is recomputed from the
issued principal/tool/workspace/action binding before a mirror is accepted.

## Opt-in and import isolation

Instantiate `CoreDurableGovernanceAdapter(enabled=True, ...)` only in an
explicitly configured, reviewed integration. Default construction is disabled.
The Cloud Server contract is loaded from its explicit D: source path through
`importlib`; the adapter does not modify `sys.path`. The loader rewrites the
contract's one known ledger import in the in-memory AST to a private package
name, avoiding collisions with Core packages. Contract import/schema drift
fails closed.

No Core startup, API, MCP or approval module was changed to instantiate this
adapter. No live service was restarted. The running Core PID 18468 therefore
does not load or use it.

## Exposed contract

- Mirror an already-issued Core operator approval to the durable ledger.
- Consume Core authority first, then the matching durable single-use record.
- Append and verify hash-chained lifecycle receipts.
- Build the existing PID/port-pinned restart plan; no restart executor is
  exposed by this adapter.
- Distinguish unauthenticated MCP HTTP 401 from a successful authenticated
  `tools/list` plus read-only `niblit_system_status` probe. Probe callbacks own
  credential retrieval; no token argument is accepted.
- Classify named tunnel configuration without touching Cloudflare.
- Report trading posture with `backend_default=paper`, `dispatched=False`,
  `dispatch_authorized=False`, and protected position `622748453` excluded.

## Required future integration review

Before runtime use, review the Core operator approval UI callback and ensure it
calls `record_operator_approval` only after the existing human-confirmation
flow succeeds. Review each mutating command path to call
`consume_approval` immediately before its existing action and to stop on any
adapter error. Do not add an MCP approval-issuance tool. Keep read-only status
and market-analysis tools separate from mutating task execution.

Then add integration tests for the exact Core UI route and mutating command
dispatch path. Only after that review should a separately approved restart
plan be prepared for Core PID 18468 and MCP Gateway PID 4404. The adapter itself
does not restart either process.

## Local tests

Run from the Core repository:

```powershell
python -B -m pytest -p no:cacheprovider --basetemp='D:\NiblitAIOS\integrations\freebuff\test-artifacts\pytest-governed-gguf' tests\test_governance_durable_adapter.py -q
```

Tests use isolated temporary SQLite files under the D: pytest base directory.
They do not open the production governed ledger or call live services.
