"""Explicitly gated PID-pinned restart/rollback orchestration.

No process-control backend is bundled. The service owner must inject a narrow
controller; default operation is dry-run and manifest flags are false.
"""
from __future__ import annotations
import time
from typing import Any,Callable,Mapping

PINNED={"niblit-mcp-gateway":(8794,4404),"niblit-core":(8801,18468)}


def _targets_match(plan:Mapping[str,Any])->bool:
    rows=plan.get("targets")
    if not isinstance(rows,list):return False
    found={}
    for row in rows:
        if not isinstance(row,dict):return False
        found[str(row.get("service_name"))]=(row.get("port"),row.get("expected_pid"))
    return all(found.get(name)==pair for name,pair in PINNED.items())


def _approval_valid(plan:Mapping[str,Any],approval:Mapping[str,Any],operation:str,now:float)->bool:
    if approval.get("change_id")!=plan.get("change_id") or approval.get("operation")!=operation:return False
    if not str(approval.get("approved_by") or "").strip():return False
    try:
        if float(approval.get("expires_at",0))<=now:return False
    except (TypeError,ValueError):return False
    try:
        supplied={(str(x.get("service_name")),int(x.get("port",-1)),int(x.get("pid",-1))) for x in approval.get("targets",[]) if isinstance(x,dict)}
        expected={(name,port,pid) for name,(port,pid) in PINNED.items()}
        return supplied==expected
    except (TypeError,ValueError,AttributeError):
        return False


def run_pid_pinned_restart(*,plan:Mapping[str,Any],approval:Mapping[str,Any]|None=None,
    observed:Mapping[int,int]|None=None,restart_service:Callable[[str,int,int],bool]|None=None,
    health_check:Callable[[str,int],bool]|None=None,dry_run:bool=True,clock:Callable[[],float]=time.time)->dict[str,Any]:
    if not _targets_match(plan):return {"ok":False,"reason":"restart_targets_not_pinned","executed":False}
    expected={port:pid for port,pid in PINNED.values()}
    if observed is not None and any(observed.get(port)!=pid for port,pid in expected.items()):
        return {"ok":False,"reason":"live_pid_port_mismatch","executed":False}
    if dry_run:
        return {"ok":True,"dry_run":True,"would_restart":["niblit-mcp-gateway","niblit-core"],"executed":False}
    if plan.get("execution_authorized") is not True or plan.get("restart_allowed") is not True:
        return {"ok":False,"reason":"restart_not_authorized_in_manifest","executed":False}
    if not approval or not _approval_valid(plan,approval,"restart",clock()):
        return {"ok":False,"reason":"explicit_restart_approval_invalid","executed":False}
    if restart_service is None or health_check is None:
        return {"ok":False,"reason":"service_owner_controller_required","executed":False}
    completed=[]
    for name in ("niblit-mcp-gateway","niblit-core"):
        port,pid=PINNED[name]
        if not restart_service(name,pid,port):
            return {"ok":False,"reason":"service_restart_refused","executed":bool(completed),"completed":completed,"rollback_required":bool(completed)}
        if not health_check(name,port):
            return {"ok":False,"reason":"post_restart_health_failed","executed":True,"completed":completed+[name],"rollback_required":True}
        completed.append(name)
    return {"ok":True,"dry_run":False,"executed":True,"completed":completed}


def run_pid_pinned_rollback(*,plan:Mapping[str,Any],approval:Mapping[str,Any]|None=None,
    observed:Mapping[int,int]|None=None,rollback_service:Callable[[str,int,int],bool]|None=None,
    health_check:Callable[[str,int],bool]|None=None,dry_run:bool=True,clock:Callable[[],float]=time.time)->dict[str,Any]:
    if not _targets_match(plan):return {"ok":False,"reason":"rollback_targets_not_pinned","executed":False}
    expected={port:pid for port,pid in PINNED.values()}
    if observed is not None and any(observed.get(port)!=pid for port,pid in expected.items()):
        return {"ok":False,"reason":"live_pid_port_mismatch","executed":False}
    if dry_run:return {"ok":True,"dry_run":True,"would_rollback":["niblit-core","niblit-mcp-gateway"],"executed":False}
    if plan.get("rollback_authorized") is not True:return {"ok":False,"reason":"rollback_not_authorized_in_manifest","executed":False}
    if not approval or not _approval_valid(plan,approval,"rollback",clock()):
        return {"ok":False,"reason":"explicit_rollback_approval_invalid","executed":False}
    if rollback_service is None or health_check is None:return {"ok":False,"reason":"service_owner_controller_required","executed":False}
    completed=[]
    for name in ("niblit-core","niblit-mcp-gateway"):
        port,pid=PINNED[name]
        if not rollback_service(name,pid,port) or not health_check(name,port):
            return {"ok":False,"reason":"rollback_service_or_health_failed","executed":bool(completed),"completed":completed}
        completed.append(name)
    return {"ok":True,"dry_run":False,"executed":True,"completed":completed}

