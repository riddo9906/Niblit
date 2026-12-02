# R24 — Runtime Operations and Recovery

## 1. Service inventory

| Service | Start | Port | Health | Logs |
|---|---|---|---|---|
| Cloud (GGUF / llama.cpp) | `python main.py` in `niblit-cloud-server` | 8791 | `/health` → `status=ready` | `D:/NiblitAIOS/r22-logs` |
| Core | `python -m uvicorn server:app --host 127.0.0.1 --port 8801` | 8801 | `/health` | same |
| Lean API | `niblit_lean_algos.analysis.api` | 8792 | app-specific | — |
| MT5 adapter | `mt5-adapter/Scripts/python.exe services/mt5_adapter/app.py` | 8793 | `/health` | `D:/NiblitAIOS/r24-logs/mt5-adapter.log` |
| Mobile gateway | inside Core when `NIBLIT_MOBILE_GATEWAY_AUTOSTART=1` | 8214 | `/mobile/health` | Core log |
| Freqtrade | Docker `freqtradeorg/freqtrade:stable` | 8080 | `/api/v1/ping` | `docker logs freqtrade` |

## 2. Launch configuration

`config/runtime.r23.json` is authoritative. R24 added:

```json
"core": { "env": {
  "NIBLIT_MT5_ADAPTER_URL": "http://127.0.0.1:8793",
  "NIBLIT_FREQTRADE_API_URL": "http://127.0.0.1:8080"
}},
"mt5_adapter": {
  "entrypoint": "services/mt5_adapter/app.py",
  "python": "D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe",
  "port": 8793,
  "env": {
    "NIBLIT_MT5_ADAPTER_PORT": "8793",
    "NIBLIT_MT5_ADAPTER_STATE": "D:/NiblitAIOS/r24-evidence/mt5-adapter",
    "NIBLIT_MT5_MAX_MARKET_VOLUME": "0.05"
  }
}
```

## 3. Standard operations

```bash
# restart Core only (Cloud and the GGUF model stay warm)
powershell.exe -NoProfile -ExecutionPolicy Bypass \
  -File scripts/niblit-runtime.ps1 restart core

# status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-runtime.ps1 status
```

The adapter is started out-of-band today. It must be launched with stdin detached and
output redirected, otherwise the launcher call blocks on the child's pipe:

```bash
cd D:/NiblitAIOS/repositories/Niblit
nohup D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe \
  services/mt5_adapter/app.py > D:/NiblitAIOS/r24-logs/mt5-adapter.log 2>&1 < /dev/null &
```

Stop it by recorded PID only — never by process-name pattern:

```bash
powershell.exe -NoProfile -Command "Stop-Process -Id <pid> -Force"
```

## 4. Health verification order

1. `curl http://127.0.0.1:8791/health` → `inference_ready: true`
2. `curl http://127.0.0.1:8801/health` → `status: ok`
3. `curl http://127.0.0.1:8793/health` → `account_classification: DEMO`
4. `curl http://127.0.0.1:8801/api/venues/overview` → every venue present
5. `curl http://127.0.0.1:8080/api/v1/ping` → 200

A process existing is not health. Each step above is a real readiness response.

## 5. Recovery scenarios

| Scenario | Symptom | Action |
|---|---|---|
| Terminal closed | adapter `/health` → degraded, `terminal_connected=false` | open and sign in to MT5; call any adapter endpoint to re-attach, or restart the adapter |
| Terminal disconnected from broker | `initialize` ok, account read fails | restore terminal connectivity; do not retry orders |
| Adapter down | Core `/api/venues/mt5/*` → HTTP 503 "adapter unreachable" | restart adapter; Core needs no restart |
| Core restarted | intents persist (SQLite); approved intents past expiry become EXPIRED | re-create the proposal if needed |
| Ambiguous submission | no clean result after timeout | **do not retry**; query `/v1/positions` and `/v1/history/deals` with the known idempotency key/order ticket, then reconcile |
| Duplicate submission attempt | HTTP 409 from adapter or Core | none required; this is the guard working |
| Stale quotes | HTTP 409 `stale_market_data` | wait for a fresh tick; FX is closed at weekends |
| Market closed | symbol reachable but tick old | expected; execution stays blocked |
| Emergency stop left active | new intents → HTTP 423 | `POST /api/venues/emergency-stop/clear` with an operator |
| Freqtrade container stopped | `/api/v1/ping` fails | `docker start freqtrade`; unrelated to Core trading |

## 6. Data locations

| Data | Path |
|---|---|
| Trade intents, approvals, control, audit | `D:/NiblitAIOS/r21-data/trading_intents.db` |
| Adapter idempotency records | `D:/NiblitAIOS/r24-evidence/mt5-adapter/idempotency.sqlite3` |
| R24 evidence | `D:/NiblitAIOS/r24-evidence/` |
| R24 logs | `D:/NiblitAIOS/r24-logs/` |
| Freqtrade database | `D:/NiblitAIOS/data/freqtrade/user_data/tradesv3.sqlite` |

Do not delete any of these to "reset" state. Intents expire on their own; the audit trail
is the record of what actually happened.

## 7. Security posture

- Adapter binds loopback only and rejects non-loopback `Host` headers.
- No credential is accepted, stored, logged or returned by the adapter or by Core's
  venue surface. Account identity is a SHA-256 prefix.
- Mobile control routes require a Client Portal session plus an owner/admin role.
- Evidence files contain redacted account references only.
