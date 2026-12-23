# R27 runtime operations

## Packaged R27 test profile

The packaged R27 candidate uses an isolated runtime topology distinct from the development service supervisor described below.

| Service | Candidate port | Lifecycle owner |
|---|---:|---|
| Core API / desktop host | 5010 | Core executable |
| Lean paper trading API | 8111 | Core MultiRepoOrchestrator |
| Freqtrade strategy/replay worker | 8151 | Core MultiRepoOrchestrator |
| Packaged Cloud inference | 8795 | Core primary desktop launcher |
| Packaged Lean analysis API | 8796 | R27 test launcher |
| Packaged MCP gateway | 8895 | R27 test launcher |

The existing development services on Core 8801, Cloud 8791, Lean analysis 8792, MCP gateway 8794, Gemini MCP edge 8795 and Desktop Commander 8796 remain separate and must not be stopped by candidate operations. Candidate ports 8795/8796 are isolated test-profile values only; on the live dev descriptor 8795 and 8796 belong to Gemini MCP and Desktop Commander.

### Ownership and shutdown

- `Start-Niblit-R27-Testing.ps1` creates a candidate-specific state directory, local service keys and a process manifest.
- It starts the packaged Lean analysis API on loopback.
- It launches `niblit.exe` with no `--serve` argument. Core's primary desktop launcher creates the authenticated UI binding, starts the Tauri UI and waits for the UI process to exit.
- The Core launcher starts and owns the packaged Cloud service when the candidate Cloud endpoint is not already healthy. The candidate Cloud endpoint is deliberately assigned port 8795.
- Core's MultiRepoOrchestrator owns the packaged Lean paper runtime and Freqtrade replay worker.
- The test launcher starts the MCP transport after Core is healthy.
- `Stop-Niblit-R27-Testing.ps1` closes the UI first, allowing Core to shut down its owned children, then calls authenticated loopback shutdown routes for Lean analysis and MCP gateway.
- `-Force` is an explicit fallback and is limited to PIDs whose executable paths are inside the candidate bundle.

### Candidate state and logs

The test profile is:

```text
%LOCALAPPDATA%\Niblit\testing-r27-mcp-20261129-01
```

It contains isolated workspace, data, chat history, permission state, traces, runtime state, logs, paper account and execution database. The GGUF model directory remains external at `D:\models`; model weights are not copied or modified by this test build.

Service control keys and the short-lived external JWT signing key are stored only in the candidate's local data directory. They are not embedded in the bundle, source control or logs. The MCP and Lean analysis shutdown routes require loopback access plus their corresponding service key.

### Test safety

The packaged profile is forced to paper/replay/observe:
- trading execution disabled;
- Freqtrade execution disabled;
- MT5 adapter disabled;
- Qdrant read-only;
- Memory Laboratory disabled.

No broker credentials or live order path are used by the test launcher.

## Development service supervisor

The following settings describe the separate development runtime, not the packaged candidate.

| Service | Port | Module | Required | Depends on |
|---|---:|---|---|---|
| `cloud` | 8791 | `main.py` | yes | none |
| `lean` | 8792 | `niblit_lean_algos.analysis.api:app` | yes | none |
| `lean_trading_runtime` | 8100 | `main.py` | yes | none in the current descriptor |
| `core` | 8801 | `server:app` | yes | cloud, lean, lean_trading_runtime |
| `mcp_gateway` | 8794 (loopback) | `modules.mcp_gateway_app:app` | no | core |

The graph also declares optional external services (`mt5_adapter`, Qdrant, Freqtrade and `ui_dev`). They are health-probed but are not started or stopped by the supervisor. Dependency ordering is a partial order, not a serial chain:

```text
cloud ─┐
lean ──┼──> core ──┬──> mcp_gateway
paper ─┘            └──> ui_dev (external)
```

The supervisor starts and stops managed services in dependency order, probes external dependencies and renders the complete graph in `doctor`; it does not run an automatic restart/recovery loop.

### Development start / stop / status

```powershell
# Validate the descriptor without starting or stopping any service
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 validate

# Read current status and dependency/process identity evidence
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 status
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 doctor

# Lifecycle actions (operator-controlled)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 start all
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 stop all
```

The supervisor validates unique dependency names, references and acyclic ordering; service ownership kinds; required flags; loopback health URLs and bind hosts; unique ports; managed service paths and entrypoints; and equality between the dependency health contract and service configuration. A single-service start checks its direct prerequisites first. A single-service stop/restart refuses while any transitive dependent is healthy; stop-all uses reverse dependency order.

Managed process identity is more than PID equality: new identity records contain the PID, executable path, process creation timestamp and SHA-256 of the OS command line. `doctor` and `status` compare these fields against the actual port listener. Existing pre-v2 identity records are intentionally reported as unverified until a planned operator-approved restart records the stronger identity; do not delete PID or identity files to silence a mismatch.

Development pid files: `D:/NiblitAIOS/runtime-state`. Development logs: `D:/NiblitAIOS/r22-logs`.

The development gateway is independent: stopping it disconnects external clients and does not touch Core, trading, inference, Qdrant or Lean. Core can run with the gateway down; the external REST facade remains inside Core.

## Development gateway configuration

| Variable | Default | Meaning |
|---|---|---|
| `NIBLIT_CORE_URL` | `http://127.0.0.1:8801` | Core base URL used by the gateway |
| `NIBLIT_EXTERNAL_ISSUER` | `http://127.0.0.1:8794` | required `iss` |
| `NIBLIT_EXTERNAL_AUDIENCE` | `niblit-mcp-gateway` | required `aud` |
| `NIBLIT_EXTERNAL_RESOURCE` | gateway origin | RFC 9728 resource identifier |
| `NIBLIT_EXTERNAL_JWT_SECRET_FILE` | — | file containing the signing key (preferred) |
| `NIBLIT_EXTERNAL_SERVICE_TOKENS` | `{}` | JSON map opaque-token → principal |
| `NIBLIT_EXTERNAL_PRINCIPALS` | — | override path to the principals file |
| `NIBLIT_EXTERNAL_EXPOSURE` | — | override path to the exposure policy |
| `NIBLIT_EXTERNAL_DATA_DIR` | `<NIBLIT_DATA_DIR>` | facade SQLite directory |
| `NIBLIT_EXTERNAL_RATE_LIMIT_PER_MINUTE` | `120` | default per-principal requests per minute (the principal's `limits.requests_per_minute` wins) |
| `NIBLIT_EXTERNAL_DAILY_QUOTA` | `2000` | default per-principal calls per UTC day (the principal's `limits.requests_per_day` wins) |
| `NIBLIT_MCP_RATE_LIMIT_PER_MINUTE` | `120` | gateway authorization endpoints, per client |
| `NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS` | `90` | external audit rows kept (`0` = forever) |
| `NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS` | `7` | idempotency keys kept; older keys no longer replay |
| `NIBLIT_EXTERNAL_OAUTH_RETENTION_DAYS` | `90` | OAuth audit rows kept |
| `NIBLIT_EXTERNAL_OAUTH_TOKEN_RETENTION_DAYS` | `7` | grace period before dead OAuth tokens are deleted |
| `NIBLIT_EXTERNAL_RETENTION` | on | `0` disables scheduled pruning (`prune_now()` still runs by hand) |
| `NIBLIT_EXTERNAL_RETENTION_INTERVAL_HOURS` | `24` | prune interval; the first pass is 30 s after startup |
| `NIBLIT_EXTERNAL_VACUUM` | on | `0` disables reclaiming free pages after a prune that deleted rows |
| `NIBLIT_EXTERNAL_MAX_BODY_BYTES` | `1048576` | request body limit |
| `NIBLIT_EXTERNAL_OAUTH` | on | `off` disables the authorization server; only Niblit credentials are accepted |
| `NIBLIT_EXTERNAL_OAUTH_SUBJECT` | `chatgpt.user` | principal OAuth tokens represent |
| `NIBLIT_EXTERNAL_RESOURCE_URL` | gateway origin | RFC 9728 resource identifier and RFC 8707 audience |

## Health checks

Packaged candidate:

```powershell
Invoke-RestMethod http://127.0.0.1:5010/health
Invoke-RestMethod http://127.0.0.1:8795/healthz
Invoke-RestMethod http://127.0.0.1:8796/healthz
Invoke-RestMethod http://127.0.0.1:8895/healthz
```

Development runtime:

```bash
curl -s http://127.0.0.1:8801/v1/external/health -H "Authorization: Bearer $TOKEN"
curl -s http://127.0.0.1:8794/healthz
```

A listening port is not proof of health, and a running process is not proof of a working service. Use health endpoints and real capability/inference calls.

## Failure modes

| Symptom | Meaning | Action |
|---|---|---|
| Core exits while booting | desktop binding, child startup or UI lifecycle failure | inspect isolated Core stdout/stderr and runtime JSONL; verify UI process path and desktop instance |
| Cloud endpoint not ready | packaged Cloud did not start or llama-server failed | inspect Cloud log under the isolated profile and confirm model file / native runtime |
| Lean analysis unavailable | packaged evidence-only API failed | inspect Lean analysis stdout/stderr; verify loopback port 8796 |
| MCP health degraded | Core unreachable or identity configuration absent | verify Core 5010, signing key file and gateway log |
| 503 `governed_command_not_registered` | governed loop reports the capability missing | inspect the Command workspace; do not add a bypass |
| 503 `capability_unavailable` | subsystem down (for example Lean) | restore the subsystem; connector remains truthful |
| 403 `policy_mismatch` | live Core metadata differs from external exposure policy | reconcile policy deliberately |

## Rollback

1. Stop the packaged candidate with `Stop-Niblit-R27-Testing.ps1`; use `-Force` only if graceful shutdown cannot complete.
2. Preserve the isolated profile and logs for diagnosis; do not delete them until test evidence is captured.
3. The candidate does not alter the development Core, Cloud, Lean analysis, MCP gateway, Qdrant or source repository state.
4. The development gateway can be stopped independently with the development service supervisor.
5. Rotate development signing keys only when intentionally invalidating development tokens; the candidate uses separate local test keys.

## Development external-surface warm-up and live-view cache (2026-11-29)

This section applies to the development Core (`server.py`, port 8801) and is
additive; it does not describe the packaged candidate above.

Startup warm-up is **on by default** again (changed 2026-12-23). Core starts a
daemon thread at import that builds `NiblitCore`, the process governed tool loop
and the reconciled exposure view. Live supervised Core measured the full build
at 117,802.5 ms on 2026-12-23 (core 21,683.3 ms, governed loop 84,010.8 ms,
reconciled 12,108.4 ms, 65 tools). It prints one line:

```
[warmup] external surface ready in 117802.5ms (core 21683.3ms, governed loop 84010.8ms, reconciled 12108.4ms, tools 65)
```

The facade single-flights that build. `/v1/external/invoke` waits for an
in-flight warm-up (`facade.wait_for_warmup`, default 150 s) **before** the
per-tool execution timeout starts. If the wait expires it returns HTTP 503
`capability_warming_up`, not `capability_timeout`. Set
`NIBLIT_EXTERNAL_WARMUP=0` to opt out and keep on-demand construction.

`GET /v1/external/health` reports the same under `warmup`
(`state` = `not_started` | `running` | `ready` | `failed`, `stages`, `total_ms`).

| Variable | Default | Meaning |
|---|---|---|
| `NIBLIT_EXTERNAL_WARMUP` | on | startup warm-up runs by default; `0`/`false`/`off` opts out to on-demand |
| `NIBLIT_EXTERNAL_WARMUP_WAIT_SECONDS` | `150` | maximum seconds an invoke waits for an in-flight warm-up before returning 503 `capability_warming_up` |
| `NIBLIT_EXTERNAL_RECONCILE_TTL` | `10` | seconds the live governed view is reused; `0` always rebuilds |

Past the TTL a read is answered from the cache immediately and the view is
rebuilt in a single-flight background thread (stale-while-revalidate), so an
external read never waits for a rebuild. A capability that becomes unavailable
can be advertised as executable for at most one TTL, then fails truthfully.

Measured on this machine, same endpoints, `D:/NiblitAIOS/r27-evidence/latency/`:

| Read after a Core restart | Before | After |
|---|---|---|
| first external call (`/v1/external/health`) | 19,727 ms | 515 ms |
| first `/v1/external/capabilities` | 27,180 ms | 277 ms |
| warm round of 5 calls | 22,291 ms | 344 ms |
| `/health` / `/capabilities` warm | 5,515 / 2,380 ms | 9 / 8 ms |

Not removed by design: the first *execution* of a capability that starts a
subsystem (`system_status` 17.4 s, `list_repositories` 6.9 s on their first call
in a process, ~200 ms and ~120 ms afterwards). That is the capability's own cold
start; hiding it would require executing capabilities at startup.

Rollback to the previous on-demand behaviour: set `NIBLIT_EXTERNAL_WARMUP=0` and
restart Core. To force no reconcile caching, also set
`NIBLIT_EXTERNAL_RECONCILE_TTL=0`.

## Metrics (2026-11-29)

`GET /v1/external/metrics` exposes the external boundary in the Prometheus text
format (`text/plain; version=0.0.4`). It is the one route without a bearer
token: a scraper holds no principal and the payload is aggregate counters, never
a request or a caller. The TCP peer must be loopback (`127.0.0.1`, `::1`,
`::ffff:127.0.0.1`); any other peer gets `403 loopback_only`. `X-Forwarded-For`
is ignored — only the socket address counts. The route is deliberately excluded
from `/v1/external/openapi.json`: it is an operations surface, not part of the
governed capability API.

Prometheus scrape configuration:

```yaml
scrape_configs:
  - job_name: niblit-external
    scrape_interval: 15s
    static_configs:
      - targets: ["127.0.0.1:8801"]
    metrics_path: /v1/external/metrics
```

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `niblit_external_calls_total` | counter | `surface`, `tool`, `status` | calls that reached the facade; `status` is `ok`, `refused`, `error` or `timeout` |
| `niblit_external_call_duration_seconds` | histogram | `surface`, `tool`, `status` | dispatcher latency; buckets 0.05 s … 300 s |
| `niblit_external_refusals_total` | counter | `tool`, `code` | governance refusals before dispatch (`role_not_permitted`, `approval_required`, `workspace_not_permitted`, `unknown_tool`, …) |
| `niblit_external_rate_limit_hits_total` | counter | `window`, `principal` | `429` answers, `window` = `minute` or `day` |
| `niblit_external_retention_runs_total` | counter | — | completed retention passes |
| `niblit_external_retention_errors_total` | counter | — | stores that failed to prune, summed over passes |
| `niblit_external_retention_last_run_timestamp_seconds` | gauge | — | Unix time of the last completed pass |
| `niblit_external_retention_last_duration_seconds` | gauge | — | duration of that pass |
| `niblit_external_retention_rows_deleted_total` | counter | `store`, `table` | rows removed |
| `niblit_external_retention_vacuum_reclaimed_bytes_total` | counter | `store` | bytes returned to the filesystem |
| `niblit_external_retention_vacuum_skipped_total` | counter | `store`, `reason` | passes that skipped `VACUUM` (`below_threshold`, `skipped:OperationalError`, …) |

`surface` is `mcp` when the gateway forwarded the call (`X-Niblit-Client:
mcp:<client>`), `rest` otherwise. The header is caller-supplied, so the label is
advisory: it splits traffic in a dashboard and never feeds a decision. Label
values are configuration- or code-sized; anything past 200 distinct values is
folded into `other`, so a caller cannot allocate series by inventing tool names
or reason codes.

### Queries an operator would use

```promql
# Call rate per tool, split by transport
sum by (surface, tool) (rate(niblit_external_calls_total[5m]))

# Success ratio at the facade (refusals and errors are not successes)
sum(rate(niblit_external_calls_total{status="ok"}[15m]))
  / sum(rate(niblit_external_calls_total[15m]))

# p95 dispatch latency overall, and per tool
histogram_quantile(0.95,
  sum by (le) (rate(niblit_external_call_duration_seconds_bucket[5m])))
histogram_quantile(0.95,
  sum by (tool, le) (rate(niblit_external_call_duration_seconds_bucket[5m])))

# Which capability is being refused, and why
sum by (tool, code) (increase(niblit_external_refusals_total[1h]))

# A client hitting its limits, by window and principal
sum by (window, principal) (increase(niblit_external_rate_limit_hits_total[15m]))

# Retention ran in the last 24 h, and is not stale
increase(niblit_external_retention_runs_total[24h])
time() - niblit_external_retention_last_run_timestamp_seconds > 129600   # 36 h

# Retention is failing, or a VACUUM keeps being skipped
increase(niblit_external_retention_errors_total[24h]) > 0
sum by (store, reason) (increase(niblit_external_retention_vacuum_skipped_total[7d]))

# Space actually returned to disk over a week
sum by (store) (increase(niblit_external_retention_vacuum_reclaimed_bytes_total[7d]))
```

Alerting starting points: hold the stale-retention alert at 36 h (one missed
daily pass plus slack) and page on
`increase(niblit_external_retention_errors_total[24h]) > 0`; a sustained
`rate_limited` share is a capacity or client-loop signal, while a spike in
`quota_exceeded` means a connector is spending its weighted budget too fast.

Limits of this surface: counters are in-process, so a Core restart starts them
at zero (use `rate`/`increase`, not raw totals, and expect a gap); the gateway's
own authorization-endpoint window and its client-side refusals are not visible
here, only what reached Core; and the histogram records the dispatcher, so it
includes queueing inside the governed runtime but not bearer verification.
