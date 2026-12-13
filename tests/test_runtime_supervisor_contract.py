from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "niblit-runtime.ps1"
CONFIG = ROOT / "config" / "runtime.r23.json"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")

pytestmark = pytest.mark.skipif(
    os.name != "nt" or not SCRIPT.is_file() or not POWERSHELL,
    reason="Windows runtime supervisor integration tests",
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run(config_path: Path, action: str, service: str | None = None):
    env = os.environ.copy()
    env["NIBLIT_RUNTIME_CONFIG"] = str(config_path)
    command = [
        POWERSHELL,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT),
        action,
    ]
    if service:
        command.append(service)
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


@pytest.fixture
def descriptor(tmp_path):
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    path = tmp_path / "runtime-test.json"

    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    return data, save


def test_live_runtime_descriptor_validates(descriptor):
    _data, save = descriptor
    result = _run(save(), "validate")
    assert result.returncode == 0, result.stdout + result.stderr
    # The revision is the descriptor's own field: assert the reported revision
    # matches the file instead of pinning an old value here.
    assert f"descriptor {_data['revision']} is valid" in result.stdout
    assert "cloud -> lean" in result.stdout


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda d: d["dependencies"][0].update(depends_on=["core"]), "cycle"),
        (
            lambda d: (
                d["lean"].update(
                    port=d["cloud"]["port"],
                    health_url=d["cloud"]["health_url"],
                ),
                next(x for x in d["dependencies"] if x["name"] == "lean").update(
                    url=d["cloud"]["health_url"]
                ),
            ),
            "share health port",
        ),
        (
            lambda d: next(
                x for x in d["dependencies"] if x["name"] == "cloud"
            ).update(url="https://example.com/health"),
            "loopback HTTP(S)",
        ),
        (lambda d: d["core"].update(host="0.0.0.0"), "bind to loopback"),
        (lambda d: d["core"].update(port=8802), "port/health_url differs"),
        (
            lambda d: d["lean_trading_runtime"].update(entrypoint="missing.py"),
            "entrypoint is missing",
        ),
        (
            lambda d: next(
                x for x in d["dependencies"] if x["name"] == "core"
            ).update(required="true"),
            "required as a boolean",
        ),
    ],
)
def test_invalid_runtime_descriptors_fail_closed(descriptor, mutate, expected):
    data, save = descriptor
    mutate(data)
    result = _run(save(), "validate")
    assert result.returncode != 0
    assert expected in (result.stdout + result.stderr)


def test_starting_core_refuses_unready_prerequisite_without_launching_it(descriptor):
    data, save = descriptor
    unavailable_port = _free_port()
    data["cloud"]["port"] = unavailable_port
    data["cloud"]["health_url"] = f"http://127.0.0.1:{unavailable_port}/healthz"
    next(x for x in data["dependencies"] if x["name"] == "cloud")["url"] = (
        data["cloud"]["health_url"]
    )
    # Exercise transitive preflight: Core depends on the paper runtime, which
    # in turn depends on Cloud. Remove Cloud from Core's direct edge.
    core_dependency = next(x for x in data["dependencies"] if x["name"] == "core")
    core_dependency["depends_on"].remove("cloud")
    trading_dependency = next(
        x for x in data["dependencies"] if x["name"] == "lean_trading_runtime"
    )
    trading_dependency["depends_on"] = ["cloud"]

    result = _run(save(), "start", "core")
    assert result.returncode != 0
    assert "prerequisite 'cloud' is not ready" in (result.stdout + result.stderr)


def test_stopping_cloud_is_blocked_while_core_dependent_is_healthy(descriptor):
    data, save = descriptor
    port = _free_port()
    ready_url = f"http://127.0.0.1:{port}/health"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ready"}')

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        data["core"]["port"] = port
        data["core"]["health_url"] = ready_url
        for name in ("core", "mcp_gateway", "ui_dev"):
            dep = next(x for x in data["dependencies"] if x["name"] == name)
            dep["url"] = ready_url
        result = _run(save(), "stop", "cloud")
        assert result.returncode != 0
        assert "Cannot stop 'cloud'" in (result.stdout + result.stderr)
        assert "core" in (result.stdout + result.stderr)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_process_identity_uses_creation_time_and_command_line_digest():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "function Get-ProcessEvidence" in source
    assert "function Test-ManagedIdentity" in source
    assert "creation_date" in source
    assert "command_line_sha256" in source
    assert "process_identity_changed" in source
    assert "verified_managed_child_listener" in source
    assert "ParentProcessId" in source
    assert "CommandLine -cne" in source
    assert "refusing to replace its lifecycle record" in source
    assert "function Repair-ManagedServiceIdentity" in source
    assert "Refusing to stop" in source


def test_runtime_descriptor_binds_one_supervisor_owner_and_model_identity(descriptor):
    data, _save = descriptor
    core_env = data["core"]["env"]
    cloud_env = data["cloud"]["env"]
    assert core_env["NIBLIT_RUNTIME_SUPERVISOR_MANAGED"] == "1"
    assert core_env["NIBLIT_API_PORT"] == str(data["core"]["port"])
    assert core_env["NIBLIT_CLOUD_SERVER_URL"] == "http://127.0.0.1:8791"
    assert core_env["NIBLIT_GGUF_MODEL_DIR"] == cloud_env["NIBLIT_GGUF_MODEL_DIR"]
    assert core_env["NIBLIT_NATIVE_MODEL_ID"] == cloud_env["NIBLIT_DEFAULT_MODEL_ID"]
    assert cloud_env["NIBLIT_DEFAULT_MODEL_ID"] == "qwen2.5-coder-3b"
    assert data["cloud"]["health_url"].endswith("/health")
    cloud_dependency = next(item for item in data["dependencies"] if item["name"] == "cloud")
    assert cloud_dependency["url"] == data["cloud"]["health_url"]

