from __future__ import annotations
from modules.pid_pinned_restart_workflow import run_pid_pinned_restart,run_pid_pinned_rollback

def plan():
 return {"change_id":"change-1","execution_authorized":False,"restart_allowed":False,"rollback_authorized":False,
 "targets":[{"service_name":"niblit-core","port":8801,"expected_pid":18468},{"service_name":"niblit-mcp-gateway","port":8794,"expected_pid":4404}]}

def test_restart_and_rollback_default_dry_run_never_call_controller():
 calls=[]
 r=run_pid_pinned_restart(plan=plan(),restart_service=lambda *a:calls.append(a) or True,health_check=lambda *_:True)
 b=run_pid_pinned_rollback(plan=plan(),rollback_service=lambda *a:calls.append(a) or True,health_check=lambda *_:True)
 assert r["dry_run"] and b["dry_run"] and not r["executed"] and not b["executed"] and calls==[]

def test_restart_requires_manifest_and_exact_unexpired_approval():
 p=plan();calls=[]
 observed={8794:4404,8801:18468}
 approval={"change_id":"change-1","operation":"restart","approved_by":"operator","expires_at":2000,
 "targets":[{"service_name":"niblit-core","port":8801,"pid":18468},{"service_name":"niblit-mcp-gateway","port":8794,"pid":4404}]}
 denied=run_pid_pinned_restart(plan=p,approval=approval,observed=observed,dry_run=False,restart_service=lambda *a:calls.append(a) or True,health_check=lambda *_:True,clock=lambda:1000)
 assert denied["reason"]=="restart_not_authorized_in_manifest" and calls==[]
 p.update(execution_authorized=True,restart_allowed=True)
 approved=run_pid_pinned_restart(plan=p,approval=approval,observed=observed,dry_run=False,restart_service=lambda *a:calls.append(a) or True,health_check=lambda *_:True,clock=lambda:1000)
 assert approved["ok"] and approved["executed"] and len(calls)==2

def test_restart_pid_mismatch_and_rollback_gate_fail_closed():
 calls=[];p=plan()
 mismatch=run_pid_pinned_restart(plan=p,observed={8794:999,8801:18468},dry_run=True)
 assert mismatch["reason"]=="live_pid_port_mismatch"
 approval={"change_id":"change-1","operation":"rollback","approved_by":"operator","expires_at":2000,
 "targets":[{"service_name":"niblit-core","port":8801,"pid":18468},{"service_name":"niblit-mcp-gateway","port":8794,"pid":4404}]}
 blocked=run_pid_pinned_rollback(plan=p,approval=approval,observed={8794:4404,8801:18468},dry_run=False,rollback_service=lambda *a:calls.append(a) or True,health_check=lambda *_:True,clock=lambda:1000)
 assert blocked["reason"]=="rollback_not_authorized_in_manifest" and calls==[]
