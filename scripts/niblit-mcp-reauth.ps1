<#
.SYNOPSIS
    Read-only report of external MCP client connections and what each one needs.

.DESCRIPTION
    Reads every external_oauth.sqlite3 under D:/NiblitAIOS/data (one per MCP gateway).
    It never writes to a database and never approves anything.

    One line per gateway:
        healthy            a live refresh token exists, so the client can reconnect alone
        consent needed     a pending authorization request waits for the operator
        reauth needed      clients exist but no live token remains, so the client must sign in again
        unused             no clients and no tokens

    Exit code 0 when no gateway needs the operator. Exit code 1 when one does.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-mcp-reauth.ps1
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts/niblit-mcp-reauth.ps1 -Json
#>
[CmdletBinding()]
param(
    [string]$DataDirectory = 'D:/NiblitAIOS/data',
    [switch]$Json
)

$python = 'C:/Python314/python.exe'
if (-not (Test-Path $python)) {
    Write-Error 'Python not found at C:/Python314/python.exe'
    exit 2
}

$code = @'
import glob, json, os, sqlite3, sys, time

root = sys.argv[1]
as_json = sys.argv[2] == '1'
now = time.time()
rows = []
for db in sorted(glob.glob(os.path.join(root, '*', 'external_oauth.sqlite3'))):
    name = os.path.basename(os.path.dirname(db))
    try:
        con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
        clients = con.execute('SELECT COUNT(*) FROM oauth_clients').fetchone()[0]
        live_refresh = con.execute("SELECT COUNT(*) FROM oauth_tokens WHERE kind='refresh' AND revoked=0 AND expires_at>?", (now,)).fetchone()[0]
        live_access = con.execute("SELECT COUNT(*) FROM oauth_tokens WHERE kind='access' AND revoked=0 AND expires_at>?", (now,)).fetchone()[0]
        pending = con.execute("SELECT COUNT(*) FROM oauth_requests WHERE status='pending' AND expires_at>?", (now,)).fetchone()[0]
        last = con.execute('SELECT event, outcome, recorded_at FROM oauth_audit ORDER BY id DESC LIMIT 1').fetchone()
        con.close()
    except Exception as exc:
        rows.append({'gateway': name, 'verdict': 'error', 'detail': type(exc).__name__})
        continue
    if pending > 0:
        verdict = 'consent_needed'
    elif live_refresh > 0:
        verdict = 'healthy'
    elif clients > 0:
        verdict = 'reauth_needed'
    elif live_access > 0:
        verdict = 'token_only'
    else:
        verdict = 'unused'
    rows.append({
        'gateway': name, 'verdict': verdict, 'clients': clients,
        'live_refresh': live_refresh, 'live_access': live_access, 'pending': pending,
        'last_event': last[0] if last else None,
        'last_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(last[2])) if last else None,
    })

needs_operator = any(r['verdict'] in ('consent_needed', 'reauth_needed', 'error') for r in rows)
if as_json:
    print(json.dumps({'checked_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)), 'needs_operator': needs_operator, 'gateways': rows}, indent=2))
else:
    for r in rows:
        if r['verdict'] == 'error':
            print(f"{r['gateway']}: error ({r['detail']})")
        else:
            print(f"{r['gateway']}: {r['verdict']} (clients={r['clients']} live_refresh={r['live_refresh']} live_access={r['live_access']} pending={r['pending']} last={r['last_event']} at {r['last_at']})")
    print('needs operator: ' + ('yes' if needs_operator else 'no'))
sys.exit(1 if needs_operator else 0)
'@

$jsonFlag = if ($Json) { '1' } else { '0' }
$output = $code | & $python - $DataDirectory $jsonFlag
$code_ = $LASTEXITCODE
$output | ForEach-Object { Write-Output $_ }
exit $code_
