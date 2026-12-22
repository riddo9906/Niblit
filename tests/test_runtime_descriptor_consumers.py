"""Every consumer takes service names, ports and routes from one descriptor.

These tests fail when a consumer stops reading the descriptor, when a port is
typed back into code, or when a generated file goes stale. They touch no
network and start nothing.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DESCRIPTOR = ROOT / "config" / "runtime.r23.json"
PS_MODULE = ROOT / "scripts" / "NiblitRuntimeDescriptor.psm1"
UI_ROOT = ROOT.parent / "niblit-ui"
VPS_CONFIG_DIR = Path(r"D:\NiblitAIOS\config")
VPS_WATCHDOG = Path(r"D:\NiblitAIOS\scripts\Watch-Niblit-VPS-MCP-Backends.ps1")
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
NODE = shutil.which("node")

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules import runtime_descriptor as reader  # noqa: E402

# Consumers that must read the one declaration instead of carrying their own.
SHARED_READER_CONSUMERS = {
    "modules/runtime_doctor.py": "runtime_descriptor",
    "scripts/r24_write_evidence.py": "runtime_descriptor",
    "scripts/Start-Niblit-Stack.ps1": "NiblitRuntimeDescriptor",
    "scripts/Start-Niblit-MT5-Adapter.ps1": "NiblitRuntimeDescriptor",
}
# A literal loopback service address is a second source of truth.
LOOPBACK_PORT = re.compile(r"\b127\.0\.0\.1:(?:8\d{3}|5432|6432)\b")


def _data() -> dict:
    return json.loads(DESCRIPTOR.read_text(encoding="utf-8-sig"))


def test_python_reader_matches_the_descriptor():
    data = _data()
    contracts = {item["name"]: item for item in data["dependencies"]}
    for name in ("core", "cloud", "mcs", "mt5_adapter"):
        assert reader.health_url(name) == contracts[name]["url"]
        assert reader.port(name) == int(contracts[name]["url"].split(":")[2].split("/")[0])
    assert reader.revision() == data["revision"]
    assert reader.base_url("core") == "http://127.0.0.1:8801"
    with pytest.raises(reader.RuntimeDescriptorError):
        reader.service("not_a_niblit_service")


def test_mcs_starts_after_core_and_cloud_and_accepts_shared_health_contract():
    data = _data()
    contracts = {item["name"]: item for item in data["dependencies"]}
    assert set(contracts["mcs"]["depends_on"]) == {"core", "cloud"}
    assert "market_source_unavailable" in contracts["mcs"]["description"]
    assert "default_model_unavailable" not in contracts["mcs"]["description"]
    order = data["startup_order"]
    assert order.index("cloud") < order.index("core") < order.index("mcs")
    assert order.index("lean") < order.index("core")
    assert order.index("lean_trading_runtime") < order.index("core")


def test_host_prerequisites_are_declared_and_not_services():
    data = _data()
    names = [item["name"] for item in data["host_prerequisites"]]
    assert names == ["postgresql", "pgbouncer"]
    ports = {int(item["port"]) for item in data["host_prerequisites"]}
    assert ports == {5432, 6432}
    service_ports = {
        int(item["url"].split(":")[2].split("/")[0]) for item in data["dependencies"]
    }
    assert not (ports & service_ports), "a host prerequisite must not be a service"


def test_vps_edge_ports_are_declared_once_in_the_descriptor():
    data = _data()
    text = json.dumps(
        {key: value for key, value in data.items() if key != "vps_mcp"}
    )
    for port in (8802, 8803, 8804, 8805):
        assert f":{port}" not in text, f"port {port} escaped the vps_mcp section"
    primary = reader.vps_profile("primary")
    backup = reader.vps_profile("backup")
    assert [item["url"].rsplit(":", 1)[1].split("/")[0] for item in primary["dependencies"] if item["kind"] == "managed"] == ["8802", "8803"]
    assert [item["url"].rsplit(":", 1)[1].split("/")[0] for item in backup["dependencies"] if item["kind"] == "managed"] == ["8804", "8805"]


@pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell is required")
def test_powershell_reader_matches_the_descriptor():
    command = (
        f"Import-Module '{PS_MODULE}' -Force; "
        "$c = Get-NiblitService -Name 'core'; $m = Get-NiblitService -Name 'mt5_adapter'; "
        "$p = @(Get-NiblitHostPrerequisites | ForEach-Object { $_.name }); "
        "@{ core = @{ port = $c.port; url = $c.health_url; kind = $c.kind }; "
        "mt5 = @{ port = $m.port; kind = $m.kind }; prerequisites = $p } | ConvertTo-Json -Depth 4"
    )
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    parsed = json.loads(result.stdout)
    data = _data()
    contracts = {item["name"]: item for item in data["dependencies"]}
    assert parsed["core"]["url"] == contracts["core"]["url"]
    assert parsed["core"]["port"] == 8801
    assert parsed["mt5"]["port"] == 8793
    assert parsed["mt5"]["kind"] == "external"
    assert parsed["prerequisites"] == ["postgresql", "pgbouncer"]


def test_every_consumer_reads_the_shared_reader():
    for relative, marker in SHARED_READER_CONSUMERS.items():
        text = (ROOT / relative).read_text(encoding="utf-8-sig")
        assert marker in text, f"{relative} no longer reads the shared runtime descriptor"


def test_consumers_do_not_carry_loopback_service_ports():
    for relative in SHARED_READER_CONSUMERS:
        text = (ROOT / relative).read_text(encoding="utf-8-sig")
        found = LOOPBACK_PORT.findall(text)
        assert not found, f"{relative} hardcodes {sorted(set(found))}"


def test_start_stack_never_starts_an_external_service():
    text = (ROOT / "scripts" / "Start-Niblit-Stack.ps1").read_text(encoding="utf-8-sig")
    # The hidden mt5_adapter start (and its per-start Core handshake) is gone.
    assert "NIBLIT_MT5_CORE_PID" not in text
    # External services are observed through the descriptor contract instead.
    assert "Get-NiblitService -Name $name" in text
    assert "kind -ne 'managed'" in text
    assert "not started by this file" in text
    # The opt-in dev server stays the one explicit operator instruction.
    assert "-WithUiDevServer" in text


@pytest.mark.skipif(NODE is None or not (UI_ROOT / "scripts" / "generate-runtime-config.mjs").is_file(),
                    reason="the niblit-ui repository is not present")
def test_ui_generated_runtime_config_is_current():
    result = subprocess.run(
        [NODE, str(UI_ROOT / "scripts" / "generate-runtime-config.mjs"), "--check"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    generated = (UI_ROOT / "src" / "config" / "runtime.generated.ts").read_text(encoding="utf-8")
    assert f'RUNTIME_REVISION = "{reader.revision()}"' in generated
    api = (UI_ROOT / "src" / "config" / "api.ts").read_text(encoding="utf-8")
    assert "runtime.generated" in api
    assert not re.search(r"127\.0\.0\.1:8\d{3}", api), "api.ts hardcodes an origin"


@pytest.mark.skipif(not VPS_CONFIG_DIR.is_dir(), reason="the VPS config directory is not present")
def test_vps_runtime_files_are_generated_from_the_descriptor():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "generate-vps-mcp-runtime.py"), "--check"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for filename, profile in (
        ("vps-mcp-primary.runtime.json", "primary"),
        ("vps-mcp-backup.runtime.json", "backup"),
    ):
        generated = json.loads((VPS_CONFIG_DIR / filename).read_text(encoding="utf-8-sig"))
        assert generated["generated_from"]["section"] == f"vps_mcp.{profile}"
        assert generated["dependencies"] == reader.vps_profile(profile)["dependencies"]


@pytest.mark.skipif(not (VPS_WATCHDOG.is_file() and POWERSHELL),
                    reason="the VPS MCP watchdog script is not present")
def test_vps_watchdog_reads_the_generated_files_through_the_shared_reader():
    text = VPS_WATCHDOG.read_text(encoding="utf-8-sig")
    assert "NiblitRuntimeDescriptor" in text, "the watchdog stopped using the shared reader"
    found = LOOPBACK_PORT.findall(text)
    assert not found, f"the watchdog hardcodes {sorted(set(found))}"
    ports = re.findall(r"\b880[2-5]\b", text)
    assert not ports, f"the watchdog hardcodes VPS ports {sorted(set(ports))}"
    assert "healthz" not in text, "the watchdog types a health route"


def _stale_copy(workdir: Path, mutate) -> Path:
    payload = json.loads((VPS_CONFIG_DIR / "vps-mcp-primary.runtime.json")
                         .read_text(encoding="utf-8-sig"))
    mutate(payload)
    target = workdir / "vps-mcp-primary.runtime.json"
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def _run_watchdog(primary: Path, log: Path):
    return subprocess.run(
        [
            POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            str(VPS_WATCHDOG), "-VerifyOnly", "-PrimaryConfig", str(primary),
            "-Log", str(log),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.fixture
def watchdog_workdir():
    import tempfile

    directory = tempfile.mkdtemp(dir=ROOT / "runtime", prefix="pytest-watchdog-")
    yield Path(directory)
    shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.skipif(not (VPS_WATCHDOG.is_file() and POWERSHELL and VPS_CONFIG_DIR.is_dir()),
                    reason="the VPS MCP watchdog script is not present")
def test_vps_watchdog_refuses_a_stale_revision(watchdog_workdir):
    primary = _stale_copy(
        watchdog_workdir,
        lambda payload: payload["generated_from"].update(revision="r0"),
    )
    log = watchdog_workdir / "watchdog.log"
    result = _run_watchdog(primary, log)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "REFUSED" in output and "stale" in output
    assert "VERIFY_ONLY_OK" not in log.read_text(encoding="utf-8-sig", errors="replace")


@pytest.mark.skipif(not (VPS_WATCHDOG.is_file() and POWERSHELL and VPS_CONFIG_DIR.is_dir()),
                    reason="the VPS MCP watchdog script is not present")
def test_vps_watchdog_refuses_content_that_was_edited_by_hand(watchdog_workdir):
    def edit(payload):
        payload["mcp_gateway_vps_gemini"]["port"] = 8899
        payload["mcp_gateway_vps_gemini"]["health_url"] = "http://127.0.0.1:8899/healthz"

    primary = _stale_copy(watchdog_workdir, edit)
    log = watchdog_workdir / "watchdog.log"
    result = _run_watchdog(primary, log)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "REFUSED" in output and "differs" in output


@pytest.mark.skipif(not (VPS_WATCHDOG.is_file() and POWERSHELL and VPS_CONFIG_DIR.is_dir()),
                    reason="the VPS MCP watchdog script is not present")
def test_vps_watchdog_accepts_the_generated_files(watchdog_workdir):
    log = watchdog_workdir / "watchdog.log"
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(VPS_WATCHDOG), "-VerifyOnly", "-Log", str(log)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verified 4 managed backends" in result.stdout
    assert "VERIFIED profile=primary" in log.read_text(encoding="utf-8-sig", errors="replace")
