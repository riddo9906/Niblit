"""Contract tests for GET /desktop/binding (desktop identity binding).

The route is loopback-only, read-only and must never expose secret-looking fields.
It is the mobile WebView / launcher counterpart of the Tauri `desktop_binding`
command, so both must report the same identity shape.
"""

import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def core():
    with patch("server.NiblitCore", return_value=MagicMock()):
        import server as srv

        srv._core = MagicMock()
        yield srv


def test_desktop_binding_reports_validated_identity(core):
    binding = core.desktop_binding(SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))

    assert isinstance(binding["core_pid"], int) and binding["core_pid"] > 0
    assert re.fullmatch(r"[a-f0-9]{32}", binding["instance"])
    assert binding["core_url"].endswith(":8801")
    assert binding["cloud_url"].endswith(":8791")
    assert binding["release"]
    assert set(binding) == {"core_url", "cloud_url", "core_pid", "instance", "release"}
    assert binding["core_pid"] == core.os.getpid()


def test_desktop_binding_never_returns_secrets(core):
    binding = core.desktop_binding(SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))

    forbidden = ("token", "secret", "password", "credential", "private_key", "authorization")
    lowered = {str(key).lower() for key in binding}
    assert not [key for key in lowered if any(part in key for part in forbidden)]
    assert all("token=" not in str(value) for value in binding.values())


def test_desktop_binding_fails_closed_without_a_bound_core(core):
    core._core = None  # pylint: disable=protected-access
    with pytest.raises(core.HTTPException) as refused:
        core.desktop_binding(SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))
    assert refused.value.status_code == 503


def test_desktop_binding_is_loopback_only(core):
    remote = TestClient(core.app, client=("203.0.113.5", 45000), raise_server_exceptions=False)
    response = remote.get("/desktop/binding")
    assert response.status_code == 403
    assert response.json()["error"] == "loopback_required"
    local = TestClient(core.app, client=("127.0.0.1", 45000), raise_server_exceptions=False)
    assert local.get("/desktop/binding").status_code == 200
