"""Audit item 6: the legacy stdio MCP bypass is removed; the gateway stays intact."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_legacy_standalone_entry_points_refuse_without_constructing_core(monkeypatch):
    from modules import mcp_server

    called = []

    def _must_not_construct(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("legacy transport must not construct NiblitCore")

    # If the old import path were still reachable, this would fail the test.
    import types
    fake_core = types.ModuleType("niblit_core")
    fake_core.NiblitCore = _must_not_construct
    monkeypatch.setitem(sys.modules, "niblit_core", fake_core)

    with pytest.raises(RuntimeError, match="legacy_stdio_mcp_removed"):
        mcp_server.run_stdio()
    with pytest.raises(RuntimeError, match="legacy_stdio_mcp_removed"):
        mcp_server.run_http_server()
    assert called == []

    source = Path(mcp_server.__file__).read_text(encoding="utf-8")
    assert "NiblitCore()" not in source
    assert "from niblit_core import" not in source


def test_legacy_module_entry_point_exits_nonzero_and_writes_no_json_rpc():
    result = subprocess.run(
        [sys.executable, "-m", "modules.mcp_server"],
        cwd=REPO,
        input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "legacy_stdio_mcp_removed" in combined
    assert '"jsonrpc"' not in result.stdout


def test_legacy_standalone_server_and_stale_configs_are_gone():
    assert not (REPO / "mcp" / "server.py").exists()
    assert not (REPO / "mcp" / "niblit-mcp.yaml").exists()
    assert not (REPO / ".continue" / "mcpServers" / "niblit-mcp.yaml").exists()
    for path in (REPO / "mcp").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "save_memory_store" not in text
        assert "open(MEMORY_FILE" not in text
        assert "write_text" not in text
        assert '"w"' not in text and "'w'" not in text


def test_governed_gateway_path_still_builds_and_exposes_governed_tools(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "mcp-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_ALLOWED_ORIGINS", raising=False)

    from modules.mcp_servers.niblit_gateway_server import build_http_app, build_server

    server = build_server(require_http_auth=False)
    tools = server._tool_manager._tools
    assert "niblit_system_status" in tools
    for legacy_name in ("niblit_chat", "niblit_remember", "read_file", "save_memory"):
        assert legacy_name not in tools
    app = build_http_app(host="127.0.0.1", path="/mcp")
    assert app is not None
