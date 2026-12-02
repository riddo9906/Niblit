"""Non-mutating D:-only remote activation readiness collector.

Local health is intentionally separate from remote activation readiness.
This module never restarts processes, reads secret files, or emits secret values.
"""
from __future__ import annotations
import hashlib,ipaddress,json,os,sqlite3,subprocess
from pathlib import Path
from typing import Any,Callable,Mapping

EXPECTED={5173:3580,8791:4256,8792:1816,8794:4404,8795:11184,8801:18468,11434:12848,11435:17616}
EXPECTED_CLOUDFLARED_PID=9632
PROTECTED_POSITION_ID="622748453"
LEDGER=Path(r"D:\NiblitAIOS\data\governed-workflows\governed-ledger.sqlite3")
RESTART_PLAN=Path(r"D:\NiblitAIOS\integrations\freebuff\docs\core-gateway-restart-plan.review.json")
GENESIS_HASH="0"*64


def _listener_snapshot()->dict[str,Any]:
    script=("$ports=@(5173,8791,8792,8794,8795,8801,11434,11435,8799);$rows=@();"
      "foreach($p in $ports){$c=Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue;"
      "if($c){foreach($x in $c){$rows += [pscustomobject]@{port=$p;pid=$x.OwningProcess;address=$x.LocalAddress}}}"
      "else{$rows += [pscustomobject]@{port=$p;pid=$null;address=$null}}};"
      "$cloud=Get-Process cloudflared -ErrorAction SilentlyContinue|Select-Object -First 1 -ExpandProperty Id;"
      "ConvertTo-Json -Compress -InputObject @{listeners=$rows;cloudflared_pid=$cloud}")
    try:
        proc=subprocess.run(["powershell","-NoProfile","-NonInteractive","-Command",script],capture_output=True,text=True,timeout=8,check=False)
        if proc.returncode:return {"ok":False,"reason":"listener_snapshot_failed"}
        data=json.loads(proc.stdout);rows=data.get("listeners",[])
        if isinstance(rows,dict):rows=[rows]
        observed={int(x["port"]):x.get("pid") for x in rows};addresses={}
        for row in rows:addresses.setdefault(int(row["port"]),set()).add(str(row.get("address") or ""))
        checks={}
        for port,pid in EXPECTED.items():
            loop=[]
            for addr in addresses.get(port,set()):
                try:loop.append(ipaddress.ip_address(addr).is_loopback)
                except ValueError:loop.append(False)
            checks[str(port)]={"expected_pid":pid,"observed_pid":observed.get(port),
              "pid_matches":observed.get(port)==pid,"loopback_only":bool(loop) and all(loop)}
        unused=observed.get(8799) is None;cloud_ok=data.get("cloudflared_pid")==EXPECTED_CLOUDFLARED_PID
        return {"ok":all(x["pid_matches"] and x["loopback_only"] for x in checks.values()) and unused and cloud_ok,
          "targets":checks,"port_8799_unused":unused,"cloudflared_pid":data.get("cloudflared_pid"),"cloudflared_pid_matches":cloud_ok}
    except Exception:return {"ok":False,"reason":"listener_snapshot_unavailable"}


def _entry_hash(previous:str,payload:dict[str,Any])->str:
    raw=json.dumps({"prev_hash":previous,"record":payload},sort_keys=True,separators=(",",":"),ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ledger_health(path:Path=LEDGER)->dict[str,Any]:
    if not path.is_file() or path.drive.lower()!="d:":return {"ok":False,"reason":"ledger_missing_or_outside_d"}
    try:
        db=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=3)
        try:
            integrity=db.execute("PRAGMA integrity_check").fetchone()[0]
            journal=db.execute("PRAGMA journal_mode").fetchone()[0]
            rows=db.execute("SELECT payload,prev_hash,entry_hash FROM audit ORDER BY seq").fetchall()
            previous=GENESIS_HASH;valid=True
            for raw,stored_previous,stored_hash in rows:
                payload=json.loads(raw);expected=_entry_hash(previous,payload)
                if stored_previous!=previous or stored_hash!=expected:valid=False;break
                previous=stored_hash
            approvals=db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
            return {"ok":integrity=="ok" and journal.lower()=="wal" and valid,"integrity_check":integrity,
              "journal_mode":journal.lower(),"approval_rows":int(approvals),"audit_records":len(rows),"hash_chain_valid":valid}
        finally:db.close()
    except Exception:return {"ok":False,"reason":"ledger_readonly_check_failed"}


def _restart_plan_health(path:Path=RESTART_PLAN)->dict[str,Any]:
    try:
        if not path.is_file() or path.drive.lower()!="d:":return {"ok":False,"reason":"restart_plan_missing_or_outside_d"}
        data=json.loads(path.read_text(encoding="utf-8"))
        targets={(str(x.get("service_name")),int(x.get("port",-1)),int(x.get("expected_pid",-1))) for x in data.get("targets",[]) if isinstance(x,dict)}
        expected={("niblit-core",8801,18468),("niblit-mcp-gateway",8794,4404)}
        pinned=targets==expected
        return {"ok":pinned,"plan_status":data.get("plan_status"),
          "execution_authorized":data.get("execution_authorized") is True,
          "restart_allowed":data.get("restart_allowed") is True,
          "targets_pinned":pinned,"rollback_authorized":data.get("rollback_authorized") is True}
    except Exception:return {"ok":False,"reason":"restart_plan_invalid"}


def _mcp_auth_status(probe:Callable[[],Mapping[str,Any]]|None)->dict[str,Any]:
    if probe is None:return {"status":"not_verified","authenticated_tools_list":False,"niblit_system_status":False,"unauthenticated_http_401":None}
    try:
        result=probe()
        tools_ok=result.get("authenticated_tools_list") is True
        status_ok=result.get("niblit_system_status") is True
        code=result.get("unauthenticated_http_status")
        if tools_ok and status_ok:state="authenticated_ready"
        elif code==401:state="unauthenticated_challenge_only"
        else:state="not_ready"
        return {"status":state,"authenticated_tools_list":tools_ok,"niblit_system_status":status_ok,
          "unauthenticated_http_401":code==401 if code is not None else None}
    except Exception:return {"status":"probe_unavailable","authenticated_tools_list":False,
      "niblit_system_status":False,"unauthenticated_http_401":None}


def build_remote_activation_preflight(*,run_validators:bool=False,
    python_executable:str=r"D:\NiblitAIOS\repositories\niblit-cloud-server\venv\Scripts\python.exe",
    validator:str=r"D:\NiblitAIOS\repositories\niblit-cloud-server\scripts\validate_named_tunnel_config.py",
    tunnel_config:str=r"D:\NiblitAIOS\integrations\freebuff\docs\cloudflared.named-tunnel.example.yml",
    demo:str=r"D:\NiblitAIOS\repositories\niblit-cloud-server\scripts\demo_governed_endpoint_workflow.py",
    mcp_readiness_probe:Callable[[],Mapping[str,Any]]|None=None,
    named_tunnel_dns_probe:Callable[[],bool]|None=None)->dict[str,Any]:
    listeners=_listener_snapshot();ledger=_ledger_health();plan=_restart_plan_health()
    # Presence is checked only in this diagnostic process environment, never by reading a service secret.
    token_present=bool(os.environ.get("NIBLIT_EXTERNAL_TOKEN","").strip())
    tunnel={"status":"not_run","config_validator_exit_code":None,"dns_verified":False}
    workflow={"status":"not_run","exit_code":None}
    if run_validators:
        for name,script,args in (("tunnel",validator,[tunnel_config]),("workflow",demo,[])):
            try:
                proc=subprocess.run([python_executable,"-B",script,*args],capture_output=True,text=True,timeout=40,check=False)
                if name=="tunnel":
                    tunnel["config_validator_exit_code"]=proc.returncode
                    tunnel["status"]="config_valid" if proc.returncode==0 else "not_ready"
                else:
                    workflow.update({"exit_code":proc.returncode,"status":"completed" if proc.returncode==0 else "not_ready"})
            except Exception:
                (tunnel if name=="tunnel" else workflow)["status"]="unavailable"
    dns_verified=False
    if named_tunnel_dns_probe is not None:
        try:dns_verified=named_tunnel_dns_probe() is True
        except Exception:dns_verified=False
    tunnel["dns_verified"]=dns_verified
    mcp=_mcp_auth_status(mcp_readiness_probe)
    local_ok=bool(listeners.get("ok") and ledger.get("ok") and plan.get("ok"))
    restart_approved=bool(plan.get("execution_authorized") and plan.get("restart_allowed"))
    rollback_approved=bool(plan.get("rollback_authorized"))
    tunnel_ready=tunnel.get("status")=="config_valid" and dns_verified
    android_live=False
    mutation_migrated=False
    event_redaction_complete=False
    operator_signoff=False
    gates={
      "core_tailscale_android_review_signoff":operator_signoff,
      "external_token_present_in_current_process_environment":token_present,
      "authenticated_gemini_tools_list":mcp["authenticated_tools_list"],
      "authenticated_niblit_system_status":mcp["niblit_system_status"],
      "unauthenticated_401_is_not_authenticated_readiness":mcp["status"]=="unauthenticated_challenge_only",
      "named_tunnel_config_validated":tunnel.get("status")=="config_valid",
      "named_tunnel_dns_verified":dns_verified,
      "core_gateway_restart_approved":restart_approved,
      "separate_rollback_approved":rollback_approved,
      "android_public_key_enrolled_and_transport_live":android_live,
      "remaining_mutation_families_migrated":mutation_migrated,
      "event_redaction_review_complete":event_redaction_complete,
      "demo_trading_approved":False,
      "live_trading_approved":False,
      "ui_launch_approved":False,
      "ui_screenshot_approved":False,
    }
    blockers=[]
    if not local_ok:blockers.append("local_listener_ledger_or_restart_manifest_health_failed")
    if not restart_approved:blockers.append("explicit_core_gateway_restart_approval_missing")
    if not token_present:blockers.append("external_token_not_provisioned_in_current_process_environment")
    if not tunnel_ready:blockers.append("named_tunnel_config_and_dns_not_both_verified")
    if mcp["status"]!="authenticated_ready":blockers.append("authenticated_gemini_tools_list_and_niblit_system_status_not_verified")
    if not android_live:blockers.append("android_public_key_enrollment_and_authenticated_transport_not_live")
    if not operator_signoff:blockers.append("core_tailscale_android_security_review_signoff_missing")
    if not mutation_migrated:blockers.append("unmigrated_mutation_families")
    if not event_redaction_complete:blockers.append("event_redaction_review_incomplete")
    remote_ready=local_ok and not blockers
    return {"ok":local_ok,"local_preflight_ok":local_ok,"remote_activation_ready":remote_ready,
      "blockers":blockers,"gates":gates,"execution_authorized":False,"restart_allowed":False,
      "rollback_authorized":False,"auto_restart":False,"backend_default":"paper","dispatched":False,
      "dispatch_authorized":False,"excluded_position_id":PROTECTED_POSITION_ID,
      "external_token_present":token_present,"external_token_check_scope":"current_preflight_process_environment_only",
      "oauth_handshake_status":mcp["status"],"authenticated_mcp":mcp,
      "listeners":listeners,"ledger":ledger,"restart_plan":plan,"named_tunnel":tunnel,
      "workflow_demo":workflow,"mutation_families_migrated":mutation_migrated,
      "event_redaction_complete":event_redaction_complete,
      "separate_operator_gates":{"demo_trading_approved":False,"live_trading_approved":False,
        "ui_launch_approved":False,"ui_screenshot_approved":False}}


def main()->int:
    report=build_remote_activation_preflight(run_validators=True)
    print(json.dumps(report,indent=2))
    return 0 if report["local_preflight_ok"] else 2

if __name__=="__main__":raise SystemExit(main())
