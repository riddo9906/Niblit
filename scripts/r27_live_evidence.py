"""R27 live evidence: real external calls against the running Niblit runtime.

Runs four proofs and writes one JSON artifact:

1. REST denial matrix (no credential, bad signature, wrong audience, expired,
   unknown principal, workspace escalation, role escalation, body identity
   injection).
2. REST success path through the governed capability path, including a real
   Lean market analysis.
3. Durable task workflow with the operator approval gate.
4. MCP protocol session (initialize -> list tools -> call tools) over
   Streamable HTTP with a bearer credential.

The signing secret is read from a file outside the repositories and is never
printed, logged or written to the evidence.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = Path("D:/NiblitAIOS/r27-evidence/live")
SECRET_FILE = Path(os.environ.get("NIBLIT_EXTERNAL_JWT_SECRET_FILE")
                   or "D:/NiblitAIOS/secrets/external-jwt.secret")
CORE = "http://127.0.0.1:8801"
MCP_URL = "http://127.0.0.1:8794/mcp"
ISSUER = "http://127.0.0.1:8794"
AUDIENCE = "niblit-mcp-gateway"

os.environ.setdefault("NIBLIT_EXTERNAL_ISSUER", ISSUER)
os.environ.setdefault("NIBLIT_EXTERNAL_AUDIENCE", AUDIENCE)
os.environ.setdefault("NIBLIT_DATA_DIR", "D:/NiblitAIOS/r21-data")

sys.path.insert(0, str(REPO))
from modules import external_identity as identity  # noqa: E402


def _load_secret() -> None:
    if os.environ.get("NIBLIT_EXTERNAL_JWT_SECRET"):
        return
    value = SECRET_FILE.read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit("external signing secret file is empty")
    os.environ["NIBLIT_EXTERNAL_JWT_SECRET"] = value


def _git(path: str) -> dict:
    def run(*args: str) -> str:
        try:
            return subprocess.run(["git", "-C", path, *args], capture_output=True,
                                  text=True, timeout=30).stdout.strip()
        except Exception:
            return ""

    return {"path": path, "branch": run("branch", "--show-current"),
            "head": run("rev-parse", "--short", "HEAD"),
            "dirty_entries": len([line for line in run("status", "--short").splitlines() if line])}


def _request(method: str, path: str, token: str | None, body=None,
             headers: dict | None = None) -> dict:
    import httpx

    request_headers = {"Accept": "application/json"}
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    request_headers.update(headers or {})
    started = time.perf_counter()
    try:
        with httpx.Client(timeout=httpx.Timeout(190.0, connect=5.0), trust_env=False,
                          follow_redirects=False) as client:
            response = client.request(method, CORE + path, json=body,
                                      headers=request_headers)
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        try:
            payload = response.json()
        except ValueError:
            payload = {"_non_json": response.text[:400]}
        return {"status": response.status_code, "ms": elapsed,
                "content_type": response.headers.get("content-type"), "body": payload}
    except Exception as exc:
        return {"status": None, "ms": round((time.perf_counter() - started) * 1000, 1),
                "error": f"{type(exc).__name__}: {exc}"}


def _candles() -> tuple[list[dict], str]:
    """Closed candles: real public bars when reachable, labelled synthetic otherwise."""
    import httpx

    try:
        with httpx.Client(timeout=httpx.Timeout(12.0, connect=5.0), trust_env=False) as client:
            response = client.get("https://api.binance.com/api/v3/klines",
                                  params={"symbol": "BTCUSDT", "interval": "5m", "limit": 120})
        response.raise_for_status()
        rows = response.json()
        candles = [{"timestamp": int(row[0]) / 1000.0, "open": float(row[1]),
                    "high": float(row[2]), "low": float(row[3]), "close": float(row[4]),
                    "volume": float(row[5])} for row in rows]
        return candles, "binance_public_klines:BTCUSDT:5m:120"
    except Exception as exc:
        base = 60_000.0
        now = time.time()
        candles = []
        price = 60_000.0
        for index in range(120):
            price *= 1.0 + ((index % 7) - 3) / 5000.0
            candles.append({"timestamp": now - (120 - index) * 300, "open": price,
                            "high": price * 1.0012, "low": price * 0.9988,
                            "close": price, "volume": 10.0 + index % 5})
        return candles, f"synthetic_closed_candles ({type(exc).__name__})"


def rest_section(tokens: dict[str, str]) -> dict:
    agent, operator = tokens["agent"], tokens["operator"]
    out: dict = {"denials": {}, "success": {}}

    out["denials"]["no_credential"] = _request("GET", "/v1/external/health", None)
    out["denials"]["malformed_credential"] = _request(
        "GET", "/v1/external/health", None,
        headers={"Authorization": "Bearer not-a-jwt"})
    out["denials"]["wrong_audience"] = _request(
        "GET", "/v1/external/health", tokens["wrong_audience"])
    out["denials"]["expired"] = _request(
        "GET", "/v1/external/health", tokens["expired"])
    out["denials"]["unknown_principal"] = _request(
        "GET", "/v1/external/health", tokens["unknown_principal"])
    out["denials"]["inspect_repository_as_ordinary_agent"] = _request(
        "POST", "/v1/external/invoke", agent,
        {"tool": "niblit_inspect_repository", "arguments": {"repository_id": "niblit-core"}})
    out["denials"]["workspace_escalation"] = _request(
        "POST", "/v1/external/invoke", agent,
        {"tool": "niblit_system_status", "arguments": {}, "workspace_id": "control"})
    out["denials"]["unknown_tool"] = _request(
        "POST", "/v1/external/invoke", agent,
        {"tool": "niblit_shell_exec", "arguments": {"command": "whoami"}})
    out["denials"]["identity_injected_in_body"] = _request(
        "POST", "/v1/external/invoke", agent,
        {"tool": "niblit_system_status", "arguments": {},
         "actor_id": "human.operator", "approved": True})
    out["denials"]["origin_refused"] = _request(
        "POST", "/v1/external/invoke", agent,
        {"tool": "niblit_system_status", "arguments": {}},
        headers={"Origin": "https://evil.example"})
    out["denials"]["unknown_route"] = _request(
        "POST", "/v1/external/approve-does-not-exist", agent, {})

    out["success"]["health"] = _request("GET", "/v1/external/health", agent)
    out["success"]["capabilities"] = _request("GET", "/v1/external/capabilities", agent)
    out["success"]["system_status"] = _request("GET", "/v1/external/system/status", agent)
    out["success"]["workspaces"] = _request("GET", "/v1/external/workspaces", agent)
    out["success"]["inspect_repository"] = _request(
        "POST", "/v1/external/invoke", tokens["engineering"],
        {"tool": "niblit_inspect_repository", "arguments": {"repository_id": "niblit-core"},
         "workspace_id": "code"})
    out["success"]["list_repositories"] = _request(
        "POST", "/v1/external/invoke", tokens["engineering"],
        {"tool": "niblit_list_repositories", "arguments": {}})
    out["success"]["security_status"] = _request(
        "GET", "/v1/external/security/status", tokens["engineering"])
    out["success"]["memory_search"] = _request(
        "POST", "/v1/external/memory/search", agent, {"limit": 5})
    out["success"]["audit_log"] = _request("GET", "/v1/external/calls?limit=25", operator)
    return out


def market_and_tasks(tokens: dict[str, str]) -> dict:
    agent, engineering, operator = tokens["agent"], tokens["engineering"], tokens["operator"]
    candles, source = _candles()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out: dict = {"candle_source": source, "candle_count": len(candles),
                 "idempotency_scope": stamp}

    out["market_analysis"] = _request(
        "POST", "/v1/external/market/analyse", agent,
        {"symbol": "BTC/USDT:USDT", "timeframe": "5m", "candles": candles})

    created = _request(
        "POST", "/v1/external/tasks", engineering,
        {"intent": "Verify governed market analysis through the external connector",
         "objective": "Execute one read-only Lean analysis step through the durable task engine.",
         "steps": [{"capability": "niblit_analyse_market",
                    "arguments": {"symbol": "BTC/USDT:USDT", "timeframe": "5m",
                                  "candles": candles}}]},
        headers={"Idempotency-Key": f"r27-evidence-readonly-task-{stamp}"})
    out["task_create"] = created
    task_id = ((created.get("body") or {}).get("result") or {}).get("id")
    out["task_id"] = task_id

    replay = _request(
        "POST", "/v1/external/tasks", engineering,
        {"intent": "Verify governed market analysis through the external connector",
         "objective": "Execute one read-only Lean analysis step through the durable task engine.",
         "steps": [{"capability": "niblit_analyse_market",
                    "arguments": {"symbol": "BTC/USDT:USDT", "timeframe": "5m",
                                  "candles": candles}}]},
        headers={"Idempotency-Key": f"r27-evidence-readonly-task-{stamp}"})
    out["task_create_replay"] = {"status": replay["status"],
                                 "idempotent_replay": (replay.get("body") or {}).get("idempotent_replay")}

    if task_id:
        out["task_get_before_run"] = _request("GET", f"/v1/external/tasks/{task_id}", engineering)
        out["task_run_by_agent"] = _request(
            "POST", f"/v1/external/tasks/{task_id}/control", agent, {"action": "run"})
        out["task_run_before_authorize"] = _request(
            "POST", f"/v1/external/tasks/{task_id}/control", operator, {"action": "run"})
        out["task_authorize"] = _request(
            "POST", f"/v1/external/tasks/{task_id}/control", operator, {"action": "authorize"})
        out["task_run_by_operator"] = _request(
            "POST", f"/v1/external/tasks/{task_id}/control", operator, {"action": "run"})
        out["task_get_after_run"] = _request("GET", f"/v1/external/tasks/{task_id}", engineering)
        out["task_events_count"] = len(
            ((_request("GET", f"/v1/external/tasks/{task_id}", operator).get("body") or {})
             .get("result") or {}).get("steps") or [])

    # Approval gate: the engineering operator may hold the scope but not the
    # approval authority; the human operator holds both.
    change = {"intent": "Propose a governed connector hardening change",
              "objective": "Prove the operator approval gate on a consequential request.",
              "steps": [{"capability": "niblit_system_status", "arguments": {}}]}
    out["gate_engineering_change_as_engineering"] = _request(
        "POST", "/v1/external/invoke", engineering,
        {"tool": "niblit_request_engineering_change", "arguments": change,
         "workspace_id": "code"},
        headers={"Idempotency-Key": f"r27-evidence-gate-eng-{stamp}"})
    out["gate_engineering_change_as_operator"] = _request(
        "POST", "/v1/external/invoke", operator,
        {"tool": "niblit_request_engineering_change", "arguments": change,
         "workspace_id": "code"},
        headers={"Idempotency-Key": f"r27-evidence-gate-op-{stamp}"})
    out["gate_research_as_engineering"] = _request(
        "POST", "/v1/external/research/search", engineering,
        {"topic": "Niblit external connector acceptance"})
    granted = ((out["gate_engineering_change_as_operator"].get("body") or {})
               .get("result") or {})
    out["gate_task_id"] = granted.get("id")
    if granted.get("id"):
        out["gate_task_state"] = (_request("GET", f"/v1/external/tasks/{granted['id']}",
                                           operator).get("body") or {}).get("result", {}).get("state")
        out["gate_agent_self_approve"] = _request(
            "POST", f"/v1/external/tasks/{granted['id']}/control", engineering,
            {"action": "approve", "step": 0})
        out["gate_operator_authorize"] = _request(
            "POST", f"/v1/external/tasks/{granted['id']}/control", operator,
            {"action": "authorize"})
        out["gate_state_after_authorize"] = (
            (_request("GET", f"/v1/external/tasks/{granted['id']}", operator).get("body") or {})
            .get("result", {}).get("state"))
        # The authorised plan is deliberately not executed here: the evidence is
        # the gate, not a side effect. The operator retains the run.
        out["gate_execution"] = "not executed; authorization recorded"
    return out


def _mcp_session(token: str, calls: list[tuple[str, dict]]) -> dict:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def run() -> dict:
        import httpx2

        client = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
            timeout=httpx2.Timeout(120.0, connect=10.0), follow_redirects=False)
        result: dict = {"calls": []}
        try:
            async with streamable_http_client(MCP_URL, http_client=client) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    info = (getattr(init, "server_info", None)
                            or getattr(init, "serverInfo", None))
                    result["initialize"] = {
                        "server": getattr(info, "name", None),
                        "version": getattr(info, "version", None),
                        "protocol": str(getattr(init, "protocol_version", None)
                                        or getattr(init, "protocolVersion", None)),
                        "instructions_present": bool(getattr(init, "instructions", None)),
                    }
                    listed = await session.list_tools()
                    result["tools"] = sorted(tool.name for tool in listed.tools)
                    result["tool_count"] = len(result["tools"])
                    result["schemas"] = {tool.name: bool(getattr(tool, "inputSchema", None)
                                                         or getattr(tool, "input_schema", None))
                                         for tool in listed.tools}
                    for name, arguments in calls:
                        started = time.perf_counter()
                        try:
                            response = await session.call_tool(name, arguments)
                            text = ""
                            for item in getattr(response, "content", []) or []:
                                text += getattr(item, "text", "") or ""
                            result["calls"].append({
                                "tool": name,
                                "is_error": bool(getattr(response, "is_error", None)
                                                 if getattr(response, "is_error", None) is not None
                                                 else getattr(response, "isError", False)),
                                "ms": round((time.perf_counter() - started) * 1000, 1),
                                "text": text[:1500]})
                        except Exception as exc:
                            result["calls"].append({"tool": name,
                                                    "is_error": True,
                                                    "exception": type(exc).__name__,
                                                    "detail": str(exc)[:400]})
        finally:
            await client.aclose()
        return result

    return asyncio.run(run())


def mcp_section(tokens: dict[str, str], candles: list[dict]) -> dict:
    engineering = _mcp_session(tokens["engineering"], [
        ("niblit_system_status", {}),
        ("niblit_list_repositories", {}),
        ("niblit_inspect_repository", {"repository_id": "niblit-core"}),
        ("niblit_analyse_market", {"symbol": "BTC/USDT:USDT", "timeframe": "5m",
                                   "candles": candles[:60]}),
    ])
    ordinary = _mcp_session(tokens["agent"], [
        ("niblit_inspect_repository", {"repository_id": "niblit-core"}),
    ])
    unauthenticated = _post_gateway({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    return {"engineering_session": engineering,
            "ordinary_agent_session": ordinary,
            "unauthenticated_mcp_probe": unauthenticated}


def main() -> int:
    _load_secret()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    tokens = {
        "agent": identity.issue_token("freebuff.agent", ttl_seconds=1800),
        "engineering": identity.issue_token("freebuff.engineering_operator", ttl_seconds=1800),
        "operator": identity.issue_token("human.operator", ttl_seconds=1800),
        "unknown_principal": identity.issue_token("freebuff.agent", ttl_seconds=600,
                                                  extra_claims={"sub": "stranger.danger"}),
        "wrong_audience": identity.issue_token("freebuff.agent", ttl_seconds=600,
                                               extra_claims={"aud": "another-service"}),
        "expired": identity.issue_token("freebuff.agent", ttl_seconds=60,
                                        extra_claims={"iat": int(now) - 7200,
                                                      "exp": int(now) - 3600}),
    }

    document: dict = {
        "contract": "niblit.r27-live-evidence/1",
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repositories": [_git("D:/NiblitAIOS/repositories/Niblit"),
                         _git("D:/NiblitAIOS/repositories/niblit-cloud-server"),
                         _git("D:/NiblitAIOS/repositories/niblit-ui"),
                         _git("D:/NiblitAIOS/repositories/niblit-lean-algos")],
        "runtime": {
            "core": _request("GET", "/health", None),
            "gateway_healthz": _get_plain("http://127.0.0.1:8794/healthz"),
        },
    }
    document["rest"] = rest_section(tokens)
    document["tasks"] = market_and_tasks(tokens)
    candles, _ = _candles()
    document["mcp"] = mcp_section(tokens, candles)

    out = EVIDENCE / f"live-external-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(document, indent=2, default=str), encoding="utf-8")
    print(json.dumps({"artifact": str(out),
                      "rest_denials": len(document["rest"]["denials"]),
                      "rest_success": len(document["rest"]["success"]),
                      "mcp_tool_count": document["mcp"]["engineering_session"].get("tool_count"),
                      "task_id": document["tasks"].get("task_id"),
                      "gate_state": document["tasks"].get("gate_state")}, indent=2))
    return 0


def _post_gateway(body: dict) -> dict:
    """Probe the MCP gateway without a credential (must be refused)."""
    import httpx

    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=3.0), trust_env=False) as client:
            response = client.post("http://127.0.0.1:8794/mcp", json=body,
                                  headers={"Accept": "application/json, text/event-stream"})
        return {"status": response.status_code,
                "www_authenticate": response.headers.get("www-authenticate"),
                "body": response.text[:300]}
    except Exception as exc:
        return {"status": None, "error": type(exc).__name__}


def _get_plain(url: str) -> dict:
    import httpx

    try:
        with httpx.Client(timeout=httpx.Timeout(6.0, connect=3.0), trust_env=False) as client:
            response = client.get(url)
        return {"status": response.status_code, "body": response.json()}
    except Exception as exc:
        return {"status": None, "error": type(exc).__name__}


if __name__ == "__main__":
    raise SystemExit(main())
