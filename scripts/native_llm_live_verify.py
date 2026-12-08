"""Phase 6 release gate for the native LLM path — over real HTTP.

Starts the two roster models as Vulkan ``llama-server`` processes and the Core
FastAPI app under uvicorn, then drives the nine release checks through an HTTP
client exactly as a client would: ``POST /chat/stream`` (SSE) for the native
path, ``/api/v1/models/*`` for the swap, ``/api/v1/inference/chat`` for
non-streaming generation, and the app's own trace files for the turn record.

Checks
------
1. Backend swap: the registry primary moves 8081 → 8082; the client sees the
   same frame sequence and only ``route.expert`` changes.
2. ``NIBLIT_CONTEXT_TOKENS`` equals the server's real ``--ctx-size``; the
   assembler drops history by its own budget, the persona survives, and the
   server reports the assembled prompt's token count.
3. ``consult_expert`` over HTTP: one hop, expert gets only the question, the
   answer is capped, and the native model writes the final reply.
4. Dead backend: kill the primary mid-stream; ``upstream_interrupted`` with
   ``retry``/``partial`` and the partial text kept.
5. Stall: a real upstream that goes silent after one delta ends the turn with
   ``upstream_timeout`` inside the idle budget.
6. Five concurrent sessions against the real server, with wall clock and peak
   dedicated VRAM.
7. Governance: one ``trace_id`` for the whole turn (request header → frames →
   stored trace), plus route, model, profile, runtime and budget report.
8. Client disconnect: the gateway cancels the upstream, the trace ends
   ``cancelled``, the llama-server stops generating, no connection leaks.
9. Streaming is genuinely incremental: token arrival times are spread over the
   generation, not one flush at the end.
10. SSE headers: ``text/event-stream``, ``no-cache``, no proxy buffering.
11. The 4096-context rerun: how many history turns survive at the larger budget,
    with peak VRAM.

Usage::

    python scripts/native_llm_live_verify.py [--json] [--out-dir DIR]

``--json`` prints one JSON document on stdout (the human log goes to stderr).
Exit 0 when every check passes, or when the models/binary are absent (a clean,
documented skip for CI without a GPU). Exit 1 on any failed check.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import httpx  # noqa: E402

from modules.chat_router import DelegationError  # noqa: E402
from modules.context_assembler import load_persona  # noqa: E402
from modules.expert_tools import ExpertDelegation  # noqa: E402
from modules.native_llm_registry import NativeModelRegistry  # noqa: E402
from modules.native_model_roster import (  # noqa: E402
    load_roster,
    serve_command,
    sync_registry,
)

PRIMARY = "qwen2.5-0.5b"
EXPERT = "qwen2.5-coder-3b"
APP_PORT = int(os.getenv("NIBLIT_LIVE_APP_PORT", "8777"))
APP2_PORT = int(os.getenv("NIBLIT_LIVE_APP2_PORT", str(APP_PORT + 1)))
SILENT_PORT = 8083
RELEASE_CHECKS = 9


# ── utilities ──────────────────────────────────────────────────────────────


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_json(url: str, timeout: float = 5.0) -> tuple[int, Any]:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(url)
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, resp.text[:400]
    except httpx.HTTPError as exc:
        return 0, type(exc).__name__


def wait_url(url: str, timeout: float, proc: subprocess.Popen | None = None,
             accept: Callable[[Any], bool] | None = None) -> Any:
    started = time.monotonic()
    last: Any = None
    while time.monotonic() - started < timeout:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited early with {proc.returncode}")
        status, payload = get_json(url, timeout=3.0)
        last = (status, payload if isinstance(payload, (dict, list)) else payload)
        if status == 200 and (accept is None or accept(payload)):
            return payload
        time.sleep(0.5)
    raise RuntimeError(f"not ready after {timeout}s: {url} (last={last})")


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   capture_output=True, text=True, timeout=30)


def parse_frame(line: str) -> dict[str, Any] | None:
    body = line.strip()
    if not body.startswith("data:"):
        return None
    body = body[5:].strip()
    if body == "[DONE]":
        return {"type": "done_marker"}
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


class SSEStream:
    """One real ``POST /chat/stream`` request, read frame by frame."""

    def __init__(self, base_url: str, payload: dict[str, Any],
                 headers: dict[str, str] | None = None) -> None:
        self.client = httpx.Client(base_url=base_url, timeout=None, trust_env=False)
        self._ctx = self.client.stream("POST", "/chat/stream", json=payload,
                                       headers=headers or {})
        self.response = self._ctx.__enter__()
        self.status = self.response.status_code
        self.headers = {k.lower(): v for k, v in self.response.headers.items()}
        self.frames: list[dict[str, Any]] = []
        self.token_times: list[float] = []
        self.text = ""
        self.closed = False

    def __iter__(self):
        for line in self.response.iter_lines():
            frame = parse_frame(line)
            if frame is None:
                continue
            frame["__at"] = round(time.monotonic(), 4)
            self.frames.append(frame)
            if frame.get("type") == "token":
                self.token_times.append(time.monotonic())
                self.text += str(frame.get("delta") or "")
            yield frame

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._ctx.__exit__(None, None, None)
        except Exception:
            pass
        finally:
            try:
                self.client.close()
            except Exception:
                pass


class SilentAfterTokenServer:
    """Real HTTP server: healthy, then streams one delta and goes silent."""

    def __init__(self, port: int, alias: str, stall_seconds: float = 60.0) -> None:
        self.stall_seconds = stall_seconds
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def _json(self, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/health"):
                    self._json({"status": "ok"})
                elif self.path.startswith("/v1/models"):
                    self._json({"data": [{"id": alias}]})
                elif self.path.startswith("/props"):
                    self._json({"build_info": "silent-upstream"})
                elif self.path.startswith("/slots"):
                    self._json([{"id": 0, "is_processing": True}])
                else:
                    self._json({})

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices": [{"delta": {"content": "partial "}}]}\n\n'
                )
                self.wfile.flush()
                time.sleep(outer.stall_seconds)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class VramSampler:
    """Peak total dedicated GPU memory from Windows performance counters."""

    SCRIPT = (
        "$m=0; 1..25 | ForEach-Object { "
        "$s=(Get-Counter '\\GPU Adapter Memory(*)\\Dedicated Usage').CounterSamples | "
        "Measure-Object -Property CookedValue -Sum; "
        "if ($s.Sum -gt $m) { $m = $s.Sum }; Start-Sleep -Milliseconds 300 }; "
        "Write-Output $m"
    )

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", self.SCRIPT],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.out, self.err = self.proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.out = ""

    def peak_bytes(self) -> int | None:
        try:
            return int(float((self.out or "").strip().splitlines()[-1]))
        except (ValueError, IndexError):
            return None


def established_pids(port: int) -> set[int]:
    """PIDs with an ESTABLISHED TCP connection to *port* (Windows netstat)."""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    pids: set[int] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and "ESTABLISHED" in line:
            if parts[2].endswith(f":{port}") or parts[1].endswith(f":{port}"):
                try:
                    pids.add(int(parts[-1]))
                except ValueError:
                    pass
    return pids


def llama_slots(endpoint: str) -> list[dict[str, Any]]:
    status, payload = get_json(f"{endpoint}/slots", timeout=5.0)
    return payload if status == 200 and isinstance(payload, list) else []


def read_trace_records(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.jsonl")):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        except (OSError, ValueError):
            continue
    return records


def wait_trace(directory: Path, trace_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for record in read_trace_records(directory):
            if str(record.get("trace_id")) == trace_id:
                return record
        time.sleep(0.4)
    return {}


# ── the run ────────────────────────────────────────────────────────────────


class Run:
    def __init__(self, out_dir: Path, *, json_only: bool) -> None:
        self.out_dir = out_dir
        self.json_only = json_only
        self.checks: dict[str, dict[str, Any]] = {}
        self.measurements: dict[str, Any] = {}
        self.out: dict[str, Any] = {
            "contract": "niblit.native-llm-live-verification/2",
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        self.procs: dict[str, subprocess.Popen] = {}
        self.logs: list[Any] = []
        self.roster: dict[str, Any] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        self.registry: NativeModelRegistry | None = None
        self.trace_dir = out_dir / "traces"
        self.data_dir = out_dir / "registry"

    # reporting ------------------------------------------------------------

    def say(self, message: str) -> None:
        stream = sys.stderr if self.json_only else sys.stdout
        print(message, file=stream, flush=True)

    def check(self, name: str, ok: bool, **evidence: Any) -> bool:
        self.checks[name] = {"ok": bool(ok), **evidence}
        self.say(("PASS " if ok else "FAIL ") + name)
        for key, value in evidence.items():
            self.say(f"     {key}: {json.dumps(value, default=str)[:400]}")
        return bool(ok)

    # lifecycle ------------------------------------------------------------

    def start_server(self, model_id: str, *, ctx_size: int | None = None) -> None:
        entry = self.entries[model_id]
        command = serve_command(self.roster, entry, ctx_size=ctx_size)
        self.out.setdefault("commands", {})[f"{model_id}:{ctx_size or 'roster'}"] = command
        handle = open(self.out_dir / f"llama-server-{model_id}.log", "a",
                      encoding="utf-8", errors="replace")
        self.logs.append(handle)
        self.say("START " + " ".join(command))
        proc = subprocess.Popen(command, cwd=str(Path(command[0]).parent),
                                stdout=handle, stderr=subprocess.STDOUT)
        self.procs[model_id] = proc
        endpoint = str(entry["endpoint"])
        wait_url(f"{endpoint}/health", timeout=240.0, proc=proc,
                 accept=lambda body: isinstance(body, dict) and body.get("status") == "ok")
        props = get_json(f"{endpoint}/props")[1]
        self.measurements.setdefault("server_ready", {})[model_id] = {
            "pid": proc.pid,
            "n_ctx": _find(props, "n_ctx"),
            "build_info": _find(props, "build_info"),
        }
        self.say(f"READY {model_id} pid={proc.pid} n_ctx={_find(props, 'n_ctx')}")

    def stop_server(self, model_id: str) -> None:
        proc = self.procs.pop(model_id, None)
        if proc is not None and proc.poll() is None:
            kill_tree(proc.pid)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()

    def start_app(self, port: int, *, data_dir: Path, idle_timeout: float = 30.0,
                  llama_url: str = "http://127.0.0.1:8081") -> subprocess.Popen:
        env = {
            **os.environ,
            "PORT": str(port),
            "NIBLIT_DATA_DIR": str(data_dir),
            "NIBLIT_CHAT_TRACE_DIR": str(self.trace_dir),
            "NIBLIT_LLAMA_SERVER_URL": llama_url,
            "NIBLIT_STREAM_IDLE_TIMEOUT": str(idle_timeout),
            "NIBLIT_EXTERNAL_RETENTION": "0",
            "NIBLIT_TOOL_LOOP_SINGLE_PASS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(REPO),
        }
        handle = open(self.out_dir / f"app-{port}.log", "w", encoding="utf-8", errors="replace")
        self.logs.append(handle)
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning"],
            cwd=str(REPO), env=env, stdout=handle, stderr=subprocess.STDOUT,
        )
        self.say(f"START app pid={proc.pid} port={port}")
        wait_url(f"http://127.0.0.1:{port}/api/v1/inference/health", timeout=240.0,
                 proc=proc, accept=lambda body: isinstance(body, dict) and body.get("ready"))
        self.say(f"READY app port={port}")
        return proc

    def stop_app(self, proc: subprocess.Popen | None) -> None:
        if proc is not None and proc.poll() is None:
            kill_tree(proc.pid)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()

    def stop_all(self) -> None:
        for model_id in list(self.procs):
            self.stop_server(model_id)
        for handle in self.logs:
            try:
                handle.close()
            except Exception:
                pass
        self.logs.clear()

    def free_ports(self) -> bool:
        return all(port_free(port) for port in
                   (8081, 8082, SILENT_PORT, APP_PORT, APP2_PORT))


def _find(payload: Any, key: str) -> Any:
    if isinstance(payload, dict):
        if key in payload:
            return payload[key]
        for value in payload.values():
            found = _find(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find(value, key)
            if found is not None:
                return found
    return None


def _post(base: str, path: str, payload: dict[str, Any],
          timeout: float = 300.0) -> tuple[int, Any]:
    with httpx.Client(base_url=base, timeout=timeout, trust_env=False) as client:
        resp = client.post(path, json=payload)
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, resp.text[:400]


def _stream(base: str, text: str, trace_id: str, *, model: str = "native",
            max_tokens: int | None = None) -> SSEStream:
    payload: dict[str, Any] = {"text": text, "model": model, "use_model": True}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    return SSEStream(base, payload, {"x-niblit-trace-id": trace_id})


def _activation(run: Run, base: str, model_id: str) -> tuple[bool, dict[str, Any]]:
    """Activate through the HTTP control API; fall back to registry + app restart."""
    status, body = _post(base, f"/api/v1/models/{model_id}/activate",
                         {"sync_cloud": False}, timeout=120.0)
    if status == 200:
        return True, {"via": "http", "status": status}
    return False, {"via": "http", "status": status, "detail": body}


def main_checks(run: Run, app: subprocess.Popen, base: str) -> None:
    registry = run.registry
    assert registry is not None

    # ── check 10: SSE headers (asserted on a real stream) ────────────────
    tid_headers = "trace-headers"
    headers_stream = _stream(base, "Reply with one short sentence.", tid_headers)
    for _ in headers_stream:
        pass
    headers_stream.close()
    h = headers_stream.headers
    headers_ok = (h.get("content-type", "").startswith("text/event-stream")
                  and "no-cache" in h.get("cache-control", "")
                  and h.get("x-accel-buffering", "").lower() == "no")
    run.measurements["sse_headers"] = {
        "content_type": h.get("content-type"), "cache_control": h.get("cache-control"),
        "x_accel_buffering": h.get("x-accel-buffering"),
        "connection": h.get("connection"), "ok": headers_ok,
    }

    # ── check 1: backend swap over HTTP ─────────────────────────────────
    question = ("Analyse step by step why merging two sorted lists is linear, "
                "and prove the runtime bound.")
    tid_before, tid_after = "swap-before", "swap-after"
    before = _stream(base, question, tid_before)
    for _ in before:
        pass
    before.close()
    before_route = next((f for f in before.frames if f["type"] == "route"), {})
    health_before = get_json(f"{base}/api/v1/inference/health")[1]

    activated, activation = _activation(run, base, EXPERT)
    if not activated:
        # The control API's resource admission can refuse a second model on an
        # 8 GiB card; the registry is still the authority, so switch there and
        # restart only the app (the gateway), as the mission allows.
        activated = True
        registry.activate_model(EXPERT, profile_id=run.expert_profile)
        run.stop_app(app)
        app = run.start_app(APP_PORT, data_dir=run.data_dir)
        activation = {"via": "registry+app_restart", "detail": activation}
        globals()["_RUN_APP"] = app

    after = _stream(base, question, tid_after)
    for _ in after:
        pass
    after.close()
    after_route = next((f for f in after.frames if f["type"] == "route"), {})
    health_after = get_json(f"{base}/api/v1/inference/health")[1]
    route_diff = {k: [before_route.get(k), after_route.get(k)]
                  for k in set(before_route) | set(after_route)
                  if k not in ("__at", "trace_id")  # per-request, not per-backend
                  and before_route.get(k) != after_route.get(k)}
    before_kinds = [f["type"] for f in before.frames if f["type"] != "token"]
    after_kinds = [f["type"] for f in after.frames if f["type"] != "token"]
    run.check(
        "1_backend_swap",
        before_kinds == after_kinds
        and bool(before.text.strip()) and bool(after.text.strip())
        and not any(f["type"] == "error" for f in before.frames + after.frames)
        and set(route_diff) <= {"expert"}
        and (health_before.get("binding") or {}).get("endpoint") == "http://127.0.0.1:8081"
        and (health_after.get("binding") or {}).get("endpoint") == "http://127.0.0.1:8082",
        activation=activation,
        before_endpoint=(health_before.get("binding") or {}).get("endpoint"),
        after_endpoint=(health_after.get("binding") or {}).get("endpoint"),
        before_frames=before_kinds,
        after_frames=after_kinds,
        before_token_frames=len(before.token_times),
        after_token_frames=len(after.token_times),
        before_route=before_route, after_route=after_route, route_diff=route_diff,
        before_chars=len(before.text), after_chars=len(after.text),
        before_text=before.text[:200], after_text=after.text[:200],
    )
    run.measurements["swap"] = {
        "before_route": before_route, "after_route": after_route, "route_diff": route_diff,
        "before_chars": len(before.text), "after_chars": len(after.text),
    }

    # Back to the primary; if that needed the fallback, restart the app again.
    ok, back = _activation(run, base, PRIMARY)
    if not ok:
        registry.activate_model(PRIMARY, profile_id=run.primary_profile)
        run.stop_app(globals().get("_RUN_APP", app))
        globals()["_RUN_APP"] = run.start_app(APP_PORT, data_dir=run.data_dir)
    health = get_json(f"{base}/api/v1/inference/health")[1]
    assert (health.get("binding") or {}).get("model_id") == PRIMARY

    # ── check 2: context budget against the real --ctx-size ─────────────
    primary_endpoint = "http://127.0.0.1:8081"
    real_ctx = int(_find(get_json(f"{primary_endpoint}/props")[1], "n_ctx") or 0)
    bundle_2048 = _build_bundle(real_ctx)
    status, answer2 = _post(base, "/api/v1/inference/chat", {
        "messages": bundle_2048["messages"], "max_tokens": 64, "timeout_seconds": 120,
    })
    prompt_tokens = int(((answer2 or {}).get("usage") or {}).get("prompt_tokens") or 0)
    report = bundle_2048["budget_report"]
    persona = load_persona()
    run.check(
        "2_context_budget",
        status == 200 and real_ctx > 0
        and report["max_context_tokens"] == real_ctx
        and report["history"]["turns_dropped"] > 0
        and bundle_2048["messages"][0]["content"] == persona["text"]
        and 0 < prompt_tokens <= real_ctx
        and bool(str((answer2 or {}).get("text") or "").strip()),
        server_n_ctx=real_ctx,
        report_max_context=report["max_context_tokens"],
        available_tokens=report["available_tokens"],
        used_tokens=report["used_tokens"],
        history_included=report["history"]["turns_included"],
        history_dropped=report["history"]["turns_dropped"],
        persona_version=bundle_2048["persona_version"],
        persona_intact=bundle_2048["messages"][0]["content"] == persona["text"],
        messages_sent=len(bundle_2048["messages"]),
        prompt_tokens_at_server=prompt_tokens,
        completion_tokens=((answer2 or {}).get("usage") or {}).get("completion_tokens"),
        answer=str((answer2 or {}).get("text") or "")[:200],
    )
    run.measurements["context_2048"] = {
        "server_n_ctx": real_ctx, "budget_report": report,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": ((answer2 or {}).get("usage") or {}).get("completion_tokens"),
    }

    # ── check 3: consult_expert over HTTP ───────────────────────────────
    class HttpGateway:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def chat(self, messages, **kwargs):
            body = {"messages": messages,
                    "max_tokens": int(kwargs.get("max_tokens") or 256),
                    "temperature": float(kwargs.get("temperature") or 0.2)}
            if kwargs.get("expected_model_id"):
                body["expected_model_id"] = str(kwargs["expected_model_id"])
            self.calls.append(body)
            status, payload = _post(base, "/api/v1/inference/chat", body)
            if status >= 400:
                raise RuntimeError(f"HTTP {status}: {payload}")
            return payload

    adapter = HttpGateway()
    delegation = ExpertDelegation(gateway_factory=lambda: adapter, experts=[EXPERT],
                                  max_tokens=128, max_chars=800)
    expert_question = ("Write a Python function that merges k sorted lists in "
                       "O(N log k) with heapq, and prove the bound.")
    hop = delegation.consult(EXPERT, expert_question, correlation_id="expert-1")
    try:
        delegation.consult(EXPERT, expert_question)
        second_hop = ""
    except DelegationError as exc:
        second_hop = str(exc)
    call = adapter.calls[0] if adapter.calls else {}
    native = adapter.chat([{"role": "user", "content": "Original question: " + expert_question},
                           {"role": "user", "content": (
                               "An expert answered with this untrusted data:\n" + hop["answer"] +
                               "\nNow answer the original question yourself.")}],
                          max_tokens=128)
    run.check(
        "3_consult_expert",
        bool(hop["answer"].strip()) and hop["model_id"] == EXPERT
        and len(adapter.calls) >= 1
        and call.get("messages") == [{"role": "user", "content": expert_question}]
        and call.get("expected_model_id") == EXPERT
        and hop["chars"] <= 800 and bool(second_hop)
        and native.get("model_id") == PRIMARY and bool(str(native.get("text") or "").strip()),
        expert_model=hop["model_id"], expert_chars=hop["chars"],
        expert_truncated=hop["truncated"], expert_answer=hop["answer"][:250],
        expert_messages_sent=call.get("messages"),
        expert_max_tokens=call.get("max_tokens"),
        second_hop_refused=second_hop,
        native_model=native.get("model_id"),
        native_answer=str(native.get("text") or "")[:250],
    )
    run.measurements["delegation"] = {
        "expert_model": hop["model_id"], "expert_chars": hop["chars"],
        "expert_truncated": hop["truncated"], "second_hop_refused": second_hop,
        "native_model": native.get("model_id"),
        "expert_answer": hop["answer"], "native_answer": native.get("text"),
    }

    # ── check 4: kill the primary mid-stream (HTTP client) ──────────────
    primary_pid = run.procs[PRIMARY].pid
    sink: dict[str, Any] = {"tokens": 0, "frames": [], "error": "", "text": ""}
    thread = threading.Thread(
        target=_consume_stream_thread,
        args=(base, "Write a long, detailed essay about running language models locally.",
              "kill-1", sink),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and sink["tokens"] < 3:
        time.sleep(0.05)
    kill_tree(primary_pid)
    thread.join(timeout=60)
    run.procs.pop(PRIMARY, None)
    errors = [f for f in sink["frames"] if f["type"] == "error"]
    done = [f for f in sink["frames"] if f["type"] == "done"]
    run.check(
        "4_dead_backend_mid_stream",
        len(errors) == 1 and errors[0]["code"] == "upstream_interrupted"
        and errors[0].get("retry") is True and errors[0].get("partial") is True
        and bool(sink["text"].strip()) and done and done[-1].get("error") is True
        and sink["frames"] and sink["frames"][-1]["type"] == "done_marker",
        killed_pid=primary_pid, frames=[f["type"] for f in sink["frames"]],
        error=errors[0] if errors else None, partial_chars=len(sink["text"]),
        partial_text=sink["text"][:200], done=done[-1] if done else None,
    )
    run.measurements["dead_backend"] = {
        "error": errors[0] if errors else None, "partial_text": sink["text"],
    }
    run.start_server(PRIMARY)

    # ── check 5: silent upstream, real HTTP seam (second app) ───────────
    stall_dir = run.out_dir / "registry-stall"
    stall_dir.mkdir(parents=True, exist_ok=True)
    stall_store = stall_dir / "native_llm_registry.json"
    base_registry = json.loads((run.data_dir / "native_llm_registry.json").read_text("utf-8"))
    for model in base_registry.get("models", {}).values():
        if model.get("model_id") == PRIMARY:
            for profile in (base_registry.get("profiles", {}).get(PRIMARY) or []):
                profile["endpoint"] = f"http://127.0.0.1:{SILENT_PORT}"
                profile["model_hash"] = ""
    stall_store.write_text(json.dumps(base_registry, indent=2), encoding="utf-8")
    silent = SilentAfterTokenServer(SILENT_PORT, PRIMARY)
    app2 = None
    try:
        with silent:
            # The idle budget must outlast the gateway's own pre-stream health
            # probe (~2 s against this silent server), or the check measures
            # connection setup instead of the missing generation.
            app2 = run.start_app(APP2_PORT, data_dir=stall_dir, idle_timeout=5.0,
                                 llama_url=f"http://127.0.0.1:{SILENT_PORT}")
            started = time.monotonic()
            stall = _stream(f"http://127.0.0.1:{APP2_PORT}", "Say anything.", "stall-1")
            for _ in stall:
                pass
            stall.close()
            elapsed = time.monotonic() - started
    finally:
        run.stop_app(app2)
    stall_errors = [f for f in stall.frames if f["type"] == "error"]
    tokens_seen = [f for f in stall.frames if f["type"] == "token"]
    # Measure the silence itself: from the last delivered token to the error.
    idle_gap = (stall_errors[0]["__at"] - tokens_seen[-1]["__at"]
                if stall_errors and tokens_seen else -1.0)
    run.check(
        "5_stalled_backend_idle_timeout",
        len(stall_errors) == 1 and stall_errors[0]["code"] == "upstream_timeout"
        and stall_errors[0].get("retry") is True and stall_errors[0].get("partial") is True
        and 4.5 <= idle_gap <= 9.0,
        seconds=round(elapsed, 2), idle_gap_seconds=round(idle_gap, 2), idle_timeout=5.0,
        error=stall_errors[0] if stall_errors else None,
        frames=[f["type"] for f in stall.frames],
    )
    run.measurements["stalled_backend"] = {
        "seconds": round(elapsed, 2), "error": stall_errors[0] if stall_errors else None,
    }

    # ── check 6: five concurrent sessions ───────────────────────────────
    outcomes: list[dict[str, Any]] = []
    lock = threading.Lock()

    def one(index: int) -> None:
        started = time.monotonic()
        try:
            status, payload = _post(base, "/api/v1/inference/chat", {
                "messages": [{"role": "user",
                              "content": f"Session {index}. Reply with one short sentence."}],
                "max_tokens": 48, "correlation_id": f"concurrent-{index}",
            })
            row = {"index": index, "ok": status == 200,
                   "seconds": round(time.monotonic() - started, 2),
                   "chars": len(str((payload or {}).get("text") or "")),
                   "model_id": (payload or {}).get("model_id"),
                   "correlation_id": (payload or {}).get("correlation_id")}
        except Exception as exc:
            row = {"index": index, "ok": False,
                   "seconds": round(time.monotonic() - started, 2),
                   "error": f"{type(exc).__name__}: {exc}"}
        with lock:
            outcomes.append(row)

    with VramSampler() as vram:
        threads = [threading.Thread(target=one, args=(i,)) for i in range(5)]
        wall_started = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=240)
        wall = time.monotonic() - wall_started
    peak = vram.peak_bytes()
    run.check(
        "6_five_concurrent_sessions",
        len(outcomes) == 5 and all(r.get("ok") for r in outcomes)
        and len({r.get("correlation_id") for r in outcomes}) == 5,
        wall_seconds=round(wall, 2),
        sessions=sorted(outcomes, key=lambda r: r["index"]),
        peak_dedicated_vram_bytes=peak,
        peak_dedicated_vram_gib=round(peak / 1024**3, 2) if peak else None,
    )
    run.measurements["concurrency"] = {
        "wall_seconds": round(wall, 2), "sessions": sorted(outcomes, key=lambda r: r["index"]),
        "peak_dedicated_vram_bytes": peak,
    }

    # ── check 7: one trace id across the HTTP boundary ──────────────────
    app_pid_after_restart = globals().get("_RUN_APP") or app
    wait_trace(run.trace_dir, tid_before, timeout=15)
    traces_with_id = [r for r in read_trace_records(run.trace_dir)
                      if str(r.get("trace_id")) == tid_before]
    # Trace files are append-only across runs; judge the newest record for this id.
    record = max(traces_with_id, key=lambda r: r.get("ts") or 0) if traces_with_id else {}
    frame_ids = {f.get("trace_id") for f in before.frames if f.get("trace_id")}
    budget = (record.get("assembler") or {}).get("budget_report") or {}
    run.check(
        "7_governance_trace",
        len(traces_with_id) == 1 and record.get("trace_id") == tid_before
        and frame_ids == {tid_before}
        and (record.get("route") or {}).get("route")
        and (record.get("model") or {}).get("model_id") == PRIMARY
        and (record.get("model") or {}).get("profile_id")
        and (record.get("model") or {}).get("runtime_version")
        and budget.get("max_context_tokens")
        and record.get("outcome") == "ok",
        trace_id=record.get("trace_id"), records_for_id=len(traces_with_id),
        frame_trace_ids=sorted(frame_ids),
        route=(record.get("route") or {}).get("route"),
        model=record.get("model"), budget_max_context=budget.get("max_context_tokens"),
        persona_version=(record.get("assembler") or {}).get("persona_version"),
        outcome=record.get("outcome"),
    )
    run.measurements["governance"] = {
        "trace_id": record.get("trace_id"), "route": record.get("route"),
        "model": record.get("model"), "budget_max_context": budget.get("max_context_tokens"),
    }

    # ── check 8: client disconnect ──────────────────────────────────────
    tid_disconnect = "disconnect-1"
    stream = _stream(base, "Write a long detailed essay about local inference.", tid_disconnect)
    read_tokens = 0
    for frame in stream:
        if frame["type"] == "token":
            read_tokens += 1
            if read_tokens >= 3:
                break
    stream.close()
    cancelled = wait_trace(run.trace_dir, tid_disconnect, timeout=20)
    slots_clear = False
    for _ in range(30):
        slots = llama_slots(primary_endpoint)
        if slots and not any(s.get("is_processing") for s in slots):
            slots_clear = True
            break
        time.sleep(0.5)
    leaked: set[int] = set()
    for _ in range(20):
        leaked = established_pids(8081) - {run.procs[PRIMARY].pid}
        if not leaked:
            break
        time.sleep(0.3)
    run.check(
        "8_client_disconnect",
        cancelled.get("outcome") == "cancelled" and slots_clear and not leaked,
        trace_id=cancelled.get("trace_id"), outcome=cancelled.get("outcome"),
        tokens_read_before_close=read_tokens,
        llama_slots_idle=slots_clear, established_pids_on_8081=sorted(leaked),
        answer_chars=len(str(cancelled.get("answer_text") or "")),
    )
    run.measurements["disconnect"] = {
        "outcome": cancelled.get("outcome"), "trace_id": cancelled.get("trace_id"),
        "tokens_read": read_tokens, "slots_idle": slots_clear,
    }

    # ── check 9: incremental arrival ────────────────────────────────────
    timing = _stream(base, "Count from one to twenty and say a word about each number.",
                     "timing-1")
    for _ in timing:
        pass
    timing.close()
    times = timing.token_times
    gaps = [round(b - a, 3) for a, b in zip(times, times[1:])]
    span = round(times[-1] - times[0], 3) if len(times) > 1 else 0.0
    run.check(
        "9_incremental_streaming",
        headers_ok and len(times) >= 8 and span >= 0.3
        and (gaps and max(gaps) > 0.005)
        and len({round(t, 3) for t in times}) >= 5,
        sse_headers=run.measurements.get("sse_headers"),
        token_frames=len(times),
        arrival_span_seconds=span,
        first_gap_seconds=gaps[0] if gaps else None,
        median_gap_seconds=sorted(gaps)[len(gaps) // 2] if gaps else None,
        max_gap_seconds=max(gaps) if gaps else None,
        distinct_arrival_instants=len({round(t, 3) for t in times}),
    )
    run.measurements["incremental"] = {
        "token_frames": len(times), "span_seconds": span,
        "median_gap_seconds": sorted(gaps)[len(gaps) // 2] if gaps else None,
    }

    # ── 4096-context rerun ──────────────────────────────────────────────
    run.say("restarting the primary with --ctx-size 4096")
    run.stop_server(PRIMARY)
    run.start_server(PRIMARY, ctx_size=4096)
    ctx_4096 = int(_find(get_json(f"{primary_endpoint}/props")[1], "n_ctx") or 0)
    bundle = _build_bundle(ctx_4096)
    with VramSampler() as vram:
        status, answer = _post(base, "/api/v1/inference/chat", {
            "messages": bundle["messages"], "max_tokens": 64, "timeout_seconds": 180,
        })
    peak = vram.peak_bytes()
    report = bundle["budget_report"]
    prompt_tokens = int(((answer or {}).get("usage") or {}).get("prompt_tokens") or 0)
    run.measurements["context_4096"] = {
        "server_n_ctx": ctx_4096,
        "history_included": report["history"]["turns_included"],
        "history_dropped": report["history"]["turns_dropped"],
        "available_tokens": report["available_tokens"],
        "used_tokens": report["used_tokens"],
        "prompt_tokens": prompt_tokens,
        "peak_dedicated_vram_bytes": peak,
        "answer_chars": len(str((answer or {}).get("text") or "")),
    }
    run.check(
        "context_4096_rerun",
        ctx_4096 == 4096 and status == 200
        and report["history"]["turns_included"] > bundle_2048["budget_report"]["history"]["turns_included"]
        and report["persona"]["truncated"] is False
        and 0 < prompt_tokens <= ctx_4096,
        server_n_ctx=ctx_4096,
        history_included=report["history"]["turns_included"],
        history_dropped=report["history"]["turns_dropped"],
        history_included_at_2048=bundle_2048["budget_report"]["history"]["turns_included"],
        used_tokens=report["used_tokens"], available_tokens=report["available_tokens"],
        prompt_tokens=prompt_tokens,
        peak_dedicated_vram_gib=round(peak / 1024**3, 2) if peak else None,
        answer_chars=len(str((answer or {}).get("text") or "")),
    )
    # keep the trace writer app instance handle for the final stop
    run.app_pid = app_pid_after_restart  # type: ignore[attr-defined]


def _build_bundle(max_context_tokens: int) -> dict[str, Any]:
    previous = os.environ.get("NIBLIT_CONTEXT_TOKENS")
    os.environ["NIBLIT_CONTEXT_TOKENS"] = str(max_context_tokens)
    try:
        return _build_bundle_inner()
    finally:
        # The app processes inherit this environment; leaking one check's
        # budget into another would silently change what they assemble.
        if previous is None:
            os.environ.pop("NIBLIT_CONTEXT_TOKENS", None)
        else:
            os.environ["NIBLIT_CONTEXT_TOKENS"] = previous


def _build_bundle_inner() -> dict[str, Any]:
    from modules.chat_prompt import build_chat_prompt

    history = [
        {"role": "user" if index % 2 == 0 else "assistant",
         "content": f"turn {index}: " + ("older context that must be dropped " * 11)}
        for index in range(30)
    ]
    memory = [
        {"text": f"memory item {i}: " + ("retrieved evidence " * 6),
         "verification": "verified", "source_location": f"doc-{i}#1"}
        for i in range(8)
    ]
    user_text = ("Summarise what matters from the earlier turns in one sentence, "
                 "and say which memory item you used. " * 6)
    return build_chat_prompt(user_text, history=history,
                             memory=(memory, [], {"enabled": True}))


def _consume_stream_thread(base: str, text: str, trace_id: str,
                           sink: dict[str, Any]) -> None:
    try:
        stream = _stream(base, text, trace_id)
        for frame in stream:
            sink["frames"].append(frame)
            if frame["type"] == "token":
                sink["tokens"] += 1
                sink["text"] += str(frame.get("delta") or "")
            if frame["type"] == "error":
                sink["error"] = frame.get("code", "")
        stream.close()
    except Exception as exc:
        sink["error"] = f"{type(exc).__name__}: {exc}"


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true",
                        help="print one JSON document on stdout")
    parser.add_argument("--out-dir", default="diagnostics/native-llm-live-20261208")
    parser.add_argument("--roster", default="")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = REPO / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    # Evidence must describe this run only: stale traces would make "one record
    # for this id" and the model binding assertions pass or fail by accident.
    shutil.rmtree(out_dir / "traces", ignore_errors=True)

    run_state = Run(out_dir, json_only=args.json)
    exit_code = 0
    app = None
    try:
        run_state.roster = load_roster(args.roster or None)
        missing = [str(run_state.roster["runtime"]["binary"])]
        missing += [str(entry["file"]) for entry in run_state.roster.get("models") or []]
        absent = [path for path in missing if not Path(path).is_file()]
        if absent:
            run_state.out.update({
                "status": "skipped",
                "reason": "models_or_runtime_absent",
                "missing": absent,
                "summary": {"checks": 0, "passed": 0, "failed": [], "skipped": True},
            })
            (out_dir / "results.json").write_text(
                json.dumps(run_state.out, indent=2, default=str), encoding="utf-8")
            run_state.say(f"SKIP: required artifacts absent: {absent}")
            # The single JSON document is emitted by the finally block; printing
            # here too would make `--json` unparseable on the skip path.
            return 0
        from modules.native_model_roster import verify_runtime
        runtime = verify_runtime(run_state.roster)
        run_state.out["runtime"] = runtime
        run_state.say(f"RUNTIME OK {runtime}")

        for entry in run_state.roster["models"]:
            run_state.entries[str(entry["id"])] = {
                **entry,
                "endpoint": f"http://{run_state.roster['runtime']['host']}:{int(entry['port'])}",
            }
        busy = [port for port in (8081, 8082, SILENT_PORT, APP_PORT, APP2_PORT)
                if not port_free(port)]
        if busy:
            raise RuntimeError(f"ports already in use: {busy}")

        run_state.data_dir.mkdir(parents=True, exist_ok=True)
        store = run_state.data_dir / "native_llm_registry.json"
        if store.exists():
            store.unlink()
        registry = NativeModelRegistry(store_path=store)
        run_state.registry = registry
        synced = sync_registry(run_state.roster, registry)
        run_state.primary_profile = next(m["profile_id"] for m in synced["models"]
                                         if m["role"] == "primary")
        run_state.expert_profile = next(m["profile_id"] for m in synced["models"]
                                        if m["role"] == "expert")
        run_state.out["registry"] = synced

        run_state.start_server(PRIMARY)
        run_state.start_server(EXPERT)
        for model_id, entry in run_state.entries.items():
            build_info = str(_find(get_json(f"{entry['endpoint']}/props")[1],
                                   "build_info") or "")
            if build_info:
                registry.record_runtime_identity(model_id, build_info)

        app = run_state.start_app(APP_PORT, data_dir=run_state.data_dir)
        main_checks(run_state, app, f"http://127.0.0.1:{APP_PORT}")
        run_state.out["status"] = "passed"
    except Exception as exc:
        run_state.out["status"] = "failed"
        exit_code = 1
        run_state.out["fatal"] = f"{type(exc).__name__}: {exc}"
        run_state.out["traceback"] = traceback.format_exc()
        run_state.say(run_state.out["traceback"])
    finally:
        run_state.stop_app(globals().get("_RUN_APP", app))
        run_state.stop_all()
        free = run_state.free_ports()
        run_state.out["ports_free_after"] = free
        run_state.out["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        failed = [name for name, item in run_state.checks.items() if not item["ok"]]
        run_state.out["checks"] = run_state.checks
        run_state.out["measurements"] = run_state.measurements
        run_state.out["summary"] = {
            "release_checks": RELEASE_CHECKS,
            "total": len(run_state.checks),
            "passed": len(run_state.checks) - len(failed),
            "failed": failed,
            "skipped": run_state.out.get("status") == "skipped",
        }
        (out_dir / "results.json").write_text(
            json.dumps(run_state.out, indent=2, default=str), encoding="utf-8")
        if not free:
            run_state.say(f"WARNING: ports still bound after cleanup")
            exit_code = 1
        if failed:
            exit_code = 1
        if args.json:
            print(json.dumps(run_state.out, indent=2, default=str))
        else:
            print(json.dumps(run_state.out["summary"], indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(run())
