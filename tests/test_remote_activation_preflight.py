from __future__ import annotations
import sqlite3
from modules.remote_activation_preflight import _ledger_health

def test_ledger_health_is_read_only_and_validates_empty_chain(tmp_path):
 path=tmp_path/"ledger.sqlite3"
 db=sqlite3.connect(path)
 db.executescript("CREATE TABLE approvals(approval_id TEXT); CREATE TABLE audit(seq INTEGER,payload TEXT,prev_hash TEXT,entry_hash TEXT);")
 db.execute("PRAGMA journal_mode=WAL")
 db.commit();db.close()
 result=_ledger_health(path)
 assert result["ok"] is True
 assert result["integrity_check"]=="ok"
 assert result["journal_mode"]=="wal"
 assert result["approval_rows"]==0
 assert result["audit_records"]==0
 assert result["hash_chain_valid"] is True
def test_preflight_reports_authentication_and_cutover_gates_separately(monkeypatch):
 from modules import remote_activation_preflight as preflight
 monkeypatch.setattr(preflight,"_listener_snapshot",lambda:{"ok":True})
 monkeypatch.setattr(preflight,"_ledger_health",lambda:{"ok":True})
 monkeypatch.setattr(preflight,"_restart_plan_health",lambda:{"ok":True,"execution_authorized":False,"restart_allowed":False,"rollback_authorized":False})
 monkeypatch.delenv("NIBLIT_EXTERNAL_TOKEN",raising=False)
 report=preflight.build_remote_activation_preflight(mcp_readiness_probe=lambda:{"unauthenticated_http_status":401})
 assert report["local_preflight_ok"] is True
 assert report["remote_activation_ready"] is False
 assert report["oauth_handshake_status"]=="unauthenticated_challenge_only"
 assert report["authenticated_mcp"]["authenticated_tools_list"] is False
 assert report["gates"]["core_gateway_restart_approved"] is False
 assert report["gates"]["separate_rollback_approved"] is False
 assert report["gates"]["demo_trading_approved"] is False
 assert report["gates"]["live_trading_approved"] is False
 assert report["gates"]["ui_launch_approved"] is False
 assert "authenticated_gemini_tools_list_and_niblit_system_status_not_verified" in report["blockers"]
 assert report["backend_default"]=="paper" and report["dispatched"] is False

def test_preflight_requires_authenticated_tools_and_system_status_and_dns(monkeypatch):
 from modules import remote_activation_preflight as preflight
 monkeypatch.setattr(preflight,"_listener_snapshot",lambda:{"ok":True})
 monkeypatch.setattr(preflight,"_ledger_health",lambda:{"ok":True})
 monkeypatch.setattr(preflight,"_restart_plan_health",lambda:{"ok":True,"execution_authorized":True,"restart_allowed":True,"rollback_authorized":False})
 monkeypatch.setenv("NIBLIT_EXTERNAL_TOKEN","nonsecret-test-presence")
 report=preflight.build_remote_activation_preflight(mcp_readiness_probe=lambda:{"authenticated_tools_list":True,"niblit_system_status":False},named_tunnel_dns_probe=lambda:True)
 assert report["authenticated_mcp"]["status"]=="not_ready"
 assert report["named_tunnel"]["dns_verified"] is True
 assert report["remote_activation_ready"] is False
 assert report["external_token_check_scope"]=="current_preflight_process_environment_only"
