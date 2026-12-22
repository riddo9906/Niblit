"""Guarded, audited quarantine recovery. These tests never touch the live ledger."""
import importlib.util
from pathlib import Path
import sqlite3
import sys

import pytest

from modules.server_manager import ServerManager
from modules.task_admission import (
    AdmissionBusy,
    AdmissionRecoveryRefused,
    TaskAuthority,
)


def _quarantined(tmp_path):
    manager = ServerManager(tmp_path / "authority.sqlite")
    authority = TaskAuthority(manager)
    lease = authority.acquire("core_tool_loop")
    authority.finish(lease["token"], uncertain=True)
    assert authority.status()["state"] == "quarantined"
    return authority, manager


def _recover(authority, **overrides):
    kwargs = dict(
        confirm_producers_stopped=True,
        producer_ports=(8801, 8791),
        model_ports=(8766, 8767),
        port_is_open=lambda _port: False,
        model_is_idle=lambda _port: True,
    )
    kwargs.update(overrides)
    return authority.recover_quarantined(**kwargs)


def test_recovery_refuses_without_confirmation_or_when_a_producer_or_model_is_not_safe(tmp_path):
    authority, manager = _quarantined(tmp_path)

    with pytest.raises(AdmissionRecoveryRefused, match="explicit confirmation"):
        _recover(authority, confirm_producers_stopped=False)
    with pytest.raises(AdmissionRecoveryRefused, match="still listening"):
        _recover(authority, port_is_open=lambda port: port == 8791)
    with pytest.raises(AdmissionRecoveryRefused, match="busy or unverified"):
        _recover(authority, model_is_idle=lambda port: port != 8767)
    with pytest.raises(AdmissionRecoveryRefused, match="unverified"):
        _recover(authority, model_is_idle=lambda _port: (_ for _ in ()).throw(RuntimeError("no slots")))
    with pytest.raises(AdmissionRecoveryRefused, match="unverified"):
        _recover(authority, port_is_open=lambda _port: (_ for _ in ()).throw(OSError("no socket")))

    assert authority.status()["state"] == "quarantined"
    with manager.db() as db:
        rows = db.execute(
            "SELECT decision FROM task_admission_audit WHERE decision='recovered'"
        ).fetchall()
    assert rows == []


def test_recovery_refuses_an_active_lease(tmp_path):
    authority = TaskAuthority(ServerManager(tmp_path / "authority.sqlite"))
    lease = authority.acquire("core_tool_loop")
    with pytest.raises(AdmissionRecoveryRefused, match="Only a quarantined"):
        _recover(authority)
    assert authority.status()["state"] == "active"
    authority.finish(lease["token"])


def test_recovery_clears_quarantined_row_and_writes_one_recovered_audit_row(tmp_path):
    authority, manager = _quarantined(tmp_path)
    with pytest.raises(AdmissionBusy):
        authority.acquire("portal_chat")

    result = _recover(authority)
    assert result["recovered"] is True
    assert result["state"] == "idle"
    assert authority.status()["state"] == "idle"

    with manager.db() as db:
        rows = db.execute(
            "SELECT request_id, owner, decision, reason FROM task_admission_audit ORDER BY id"
        ).fetchall()
        assert db.execute("SELECT COUNT(*) FROM task_admission").fetchone()[0] == 0
    assert [(row["request_id"], row["owner"], row["decision"]) for row in rows] == [
        (None, "core_tool_loop", "recovered"),
    ]
    assert rows[0]["reason"]

    lease = authority.acquire("portal_chat")
    assert lease["owner"] == "portal_chat"
    authority.finish(lease["token"])


def test_owner_cli_wires_explicit_confirmation_to_shared_recovery(tmp_path, monkeypatch):
    ledger = tmp_path / "ledger.sqlite3"
    sqlite3.connect(ledger).close()
    script = Path(__file__).resolve().parents[1] / "scripts" / "runtime-task-status.py"
    spec = importlib.util.spec_from_file_location("runtime_task_status", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setattr(module, "dotenv_values",
                        lambda _path: {"NIBLIT_MEMORY_LAB_LEDGER": str(ledger)})
    monkeypatch.setattr(
        module, "recover_quarantined",
        lambda db, **kwargs: calls.append(kwargs) or {"recovered": False, "state": "idle"})
    monkeypatch.setattr(sys, "argv", [
        "runtime-task-status.py", "--recover", "--confirm-producers-stopped"])
    module.main()
    assert calls and calls[0]["confirm_producers_stopped"] is True
    assert calls[0]["producer_ports"] == module.PRODUCER_PORTS
    assert {8794, 8795, 8796, 8797, 8798, 8806, 8807} <= set(module.PRODUCER_PORTS)
    assert calls[0]["model_ports"] == module.MODEL_PORTS
    assert calls[0]["key_path"] == module.ROOT / "runtime/client-portal/gguf-api-key"


def test_recovery_audit_failure_rolls_back_the_row_delete(tmp_path):
    authority, manager = _quarantined(tmp_path)
    with manager.db() as db:
        db.execute(
            "CREATE TRIGGER fail_recovery_audit BEFORE INSERT ON task_admission_audit "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
        )
    with pytest.raises(Exception, match="audit unavailable"):
        _recover(authority)
    assert authority.status()["state"] == "quarantined"
