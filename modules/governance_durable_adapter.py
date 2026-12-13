"""Opt-in Core adapter for the Cloud Server durable governance ledger.

Core's approval_authority remains the sole approval issuer and policy authority.
This adapter mirrors an already-issued, operator-confirmed Core approval into
the D:-resident hash-chained ledger and requires both Core consumption and
durable mirror consumption before a caller may proceed. Importing this module
never opens the ledger or changes live runtime behavior.
"""
from __future__ import annotations

import ast
import hashlib
import hmac
import importlib.util
import re
import sys
import threading
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

DEFAULT_CONTRACT_ROOT = Path(r"D:\NiblitAIOS\repositories\niblit-cloud-server")
DEFAULT_LEDGER_PATH = Path(r"D:\NiblitAIOS\data\governed-workflows\governed-ledger.sqlite3")
PROTECTED_POSITION_ID = "622748453"
ALLOWED_ACTIONS = {
    "external_token.provision", "service.restart", "mcp.external.verify",
    "trading.demo.dispatch", "trading.live.dispatch",
    "desktop.screenshot.capture", "operator.command.execute",
}
_EXPECTED_RESTART = {
    "niblit-core": {"port": 8801, "pid": 18468},
    "niblit-mcp-gateway": {"port": 8794, "pid": 4404},
}


class DurableGovernanceAdapterError(RuntimeError):
    """Stable, secret-free adapter refusal."""


def _load_contract_modules(contract_root: Path):
    """Load the contract under a private package name without sys.path changes."""
    trading_dir = contract_root / "app" / "trading"
    ledger_path = trading_dir / "governed_ledger.py"
    workflow_path = trading_dir / "governed_workflows.py"
    if not ledger_path.is_file() or not workflow_path.is_file():
        raise DurableGovernanceAdapterError("durable_contract_unavailable")
    package_name = "_niblit_durable_governance_contract"
    package = sys.modules.get(package_name)
    if package is None:
        package = types.ModuleType(package_name)
        package.__path__ = [str(trading_dir)]
        package.__package__ = package_name
        sys.modules[package_name] = package
    ledger_name = f"{package_name}.governed_ledger"
    if ledger_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(ledger_name, ledger_path)
        if spec is None or spec.loader is None:
            raise DurableGovernanceAdapterError("durable_contract_load_failed")
        ledger_module = importlib.util.module_from_spec(spec)
        sys.modules[ledger_name] = ledger_module
        try:
            spec.loader.exec_module(ledger_module)
        except Exception:
            sys.modules.pop(ledger_name, None)
            raise
    mt5_gov_name = f"{package_name}.mt5_governance"
    mt5_gov_path = trading_dir / "mt5_governance.py"
    if mt5_gov_name not in sys.modules and mt5_gov_path.is_file():
        spec = importlib.util.spec_from_file_location(mt5_gov_name, mt5_gov_path)
        if spec is None or spec.loader is None:
            raise DurableGovernanceAdapterError("durable_contract_load_failed")
        mt5_gov_module = importlib.util.module_from_spec(spec)
        sys.modules[mt5_gov_name] = mt5_gov_module
        try:
            spec.loader.exec_module(mt5_gov_module)
        except Exception:
            sys.modules.pop(mt5_gov_name, None)
            raise
    workflow_name = f"{package_name}.governed_workflows"
    if workflow_name not in sys.modules:
        tree = ast.parse(workflow_path.read_text(encoding="utf-8"), filename=str(workflow_path))
        class _PrivateLedgerImport(ast.NodeTransformer):
            replacements = 0
            def visit_ImportFrom(self, node):
                if node.module == "app.trading.governed_ledger":
                    node.module = ledger_name
                    self.replacements += 1
                elif node.module == "app.trading.mt5_governance" and mt5_gov_name in sys.modules:
                    node.module = mt5_gov_name
                return node
        rewrite = _PrivateLedgerImport()
        tree = rewrite.visit(tree)
        ast.fix_missing_locations(tree)
        if rewrite.replacements != 1:
            raise DurableGovernanceAdapterError("durable_contract_import_contract_changed")
        workflow_module = types.ModuleType(workflow_name)
        workflow_module.__file__ = str(workflow_path)
        workflow_module.__package__ = package_name
        sys.modules[workflow_name] = workflow_module
        try:
            exec(compile(tree, str(workflow_path), "exec"), workflow_module.__dict__)
        except Exception:
            sys.modules.pop(workflow_name, None)
            raise
    return (sys.modules[ledger_name], sys.modules[workflow_name])


def _approval_ref(approval_id: str) -> str:
    supplied = str(approval_id or "").strip()
    if not supplied:
        raise DurableGovernanceAdapterError("approval_required")
    return hashlib.sha256(supplied.encode("utf-8")).hexdigest()


class CoreDurableGovernanceAdapter:
    """Explicitly activated bridge; disabled by default and never auto-wired."""

    def __init__(self, *, enabled: bool = False,
                 ledger_path: str | Path = DEFAULT_LEDGER_PATH,
                 contract_root: str | Path = DEFAULT_CONTRACT_ROOT,
                 core_approval_authority: Any = None) -> None:
        self.enabled = bool(enabled)
        self.ledger_path = Path(ledger_path)
        self.contract_root = Path(contract_root)
        self._core_authority = core_approval_authority
        self._lock = threading.RLock()
        self._ledger = None
        self._workflow_module = None
        if self.enabled:
            if not str(self.ledger_path).lower().startswith("d:\\"):
                raise DurableGovernanceAdapterError("ledger_path_must_be_on_d")
            ledger_module, self._workflow_module = _load_contract_modules(self.contract_root)
            self._ledger = ledger_module.DurableGovernedLedger(self.ledger_path)

    def _require_enabled(self) -> None:
        if not self.enabled or self._ledger is None:
            raise DurableGovernanceAdapterError("adapter_disabled")

    def _authority(self):
        if self._core_authority is not None:
            return self._core_authority
        from modules import approval_authority
        self._core_authority = approval_authority
        return self._core_authority

    def record_operator_approval(self, *, core_approval: Mapping[str, Any],
                                 action: str, scope: str, environment: str,
                                 approver: str, binding: Mapping[str, Any],
                                 operator_confirmed: bool,
                                 issuer_channel: str) -> dict[str, Any]:
        """Mirror only an approval already issued by Core's operator authority.

        There is intentionally no method here that creates Core approvals.
        External/MCP callers and the niblit.approve tool cannot self-approve.
        """
        self._require_enabled()
        if (operator_confirmed is not True
                or issuer_channel not in {"core_operator_ui", "desktop", "phone", "signed_operator", "operator_ui"}):
            raise DurableGovernanceAdapterError("operator_approval_required")
        if str(action) not in ALLOWED_ACTIONS:
            raise DurableGovernanceAdapterError("unsupported_governed_action")
        core_id = str(core_approval.get("approval_id") or "").strip()
        if not core_id:
            raise DurableGovernanceAdapterError("core_approval_reference_missing")
        principal = str(core_approval.get("principal_id") or "").strip()
        tool = str(core_approval.get("tool_name") or "").strip()
        workspace = str(core_approval.get("workspace_root") or "").strip()
        try:
            expected_digest = self._authority().canonical_action_digest(
                principal_id=principal, tool_name=tool,
                workspace_root=workspace, action=binding)
        except Exception:
            raise DurableGovernanceAdapterError("core_approval_binding_invalid") from None
        if not principal or not tool or not workspace or not expected_digest:
            raise DurableGovernanceAdapterError("core_approval_binding_invalid")
        if not hmac.compare_digest(
            str(core_approval.get("action_digest") or ""), str(expected_digest)):
            raise DurableGovernanceAdapterError("core_approval_digest_mismatch")
        now = datetime.now(timezone.utc)
        created = core_approval.get("created_at")
        expires = core_approval.get("expires_at")
        try:
            created_at = datetime.fromtimestamp(float(created), timezone.utc) if created is not None else now
            expires_at = datetime.fromtimestamp(float(expires), timezone.utc)
        except (TypeError, ValueError, OverflowError):
            raise DurableGovernanceAdapterError("core_approval_expiry_invalid") from None
        if expires_at <= now:
            raise DurableGovernanceAdapterError("core_approval_expired")
        ref = _approval_ref(core_id)
        payload = {
            "approval_id": ref,
            "action": str(action),
            "scope": str(scope)[:160],
            "environment": str(environment)[:32],
            "approver": str(approver)[:128],
            "issued_at": created_at.isoformat(),
            "expires_at": expires_at.isoformat(),
            "single_use": True,
            "binding": {**dict(binding), "_core_principal_id": principal,
                        "_core_tool_name": tool, "_core_workspace_root": workspace},
        }
        with self._lock:
            try:
                if not self._ledger.create_approval(payload):
                    raise DurableGovernanceAdapterError("approval_mirror_already_exists")
                self._ledger.append_audit({
                    "actor": str(approver)[:128], "action": "core.approval.mirror",
                    "scope": str(scope)[:160], "approval_ref": ref,
                    "result": "mirrored_operator_approval",
                    "timestamp": now.isoformat(),
                    "action_digest": str(core_approval.get("action_digest") or "")[:64],
                })
            except DurableGovernanceAdapterError:
                raise
            except Exception:
                raise DurableGovernanceAdapterError("durable_approval_mirror_failed") from None
        return {"mirrored": True, "durable_approval_ref": ref,
                "single_use": True, "authority": "core_approval_authority"}

    def consume_approval(self, *, approval_id: str, principal_id: str,
                         tool_name: str, workspace_root: str,
                         action: Mapping[str, Any],
                         now: float | None = None) -> dict[str, Any]:
        """Consume Core authority first, then its durable mirror; fail closed."""
        self._require_enabled()
        ref = _approval_ref(approval_id)
        with self._lock:
            try:
                result = self._authority().consume_approval(
                    approval_id=approval_id, principal_id=principal_id,
                    tool_name=tool_name, workspace_root=workspace_root,
                    action=action, now=now)
                if not result.get("consumed"):
                    raise DurableGovernanceAdapterError("core_approval_not_consumed")
                if not self._ledger.consume_approval(ref):
                    raise DurableGovernanceAdapterError("durable_approval_replayed_or_missing")
                self._ledger.append_audit({
                    "actor": str(principal_id)[:128],
                    "action": "core.approval.consume",
                    "scope": str(tool_name)[:160], "approval_ref": ref,
                    "result": "core_and_durable_consumed",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "action_digest": str(result.get("action_digest") or "")[:64],
                })
                return {"consumed": True, "durable_consumed": True,
                        "action_digest": result.get("action_digest")}
            except DurableGovernanceAdapterError:
                raise
            except Exception as exc:
                code = getattr(exc, "code", "core_approval_refused")
                try:
                    self._ledger.append_audit({
                        "actor": str(principal_id)[:128],
                        "action": "core.approval.consume",
                        "scope": str(tool_name)[:160], "approval_ref": ref,
                        "result": re.sub(r"[^a-zA-Z0-9_.-]", "_", str(code))[:80],
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })
                except Exception:
                    pass
                raise DurableGovernanceAdapterError("core_approval_refused") from None

    def build_restart_plan(self, *, observed_services: Mapping[str, Mapping[str, int]],
                           change_id: str) -> dict[str, Any]:
        self._require_enabled()
        return self._workflow_module.build_restart_plan_manifest(
            observed_services={name: dict(row) for name, row in observed_services.items()},
            change_id=str(change_id))

    def verify_mcp_handshake(self, *, endpoint_url: str,
                             public_health_status: int | None,
                             unauthenticated_mcp_status: int | None,
                             www_authenticate: str = "",
                             authenticated_probe=None) -> dict[str, Any]:
        self._require_enabled()
        return self._workflow_module.verify_authenticated_mcp_handshake(
            endpoint_url=endpoint_url,
            public_health_status=public_health_status,
            unauthenticated_mcp_status=unauthenticated_mcp_status,
            www_authenticate=www_authenticate,
            authenticated_probe=authenticated_probe)

    def classify_tunnel(self, *, endpoint_url: str,
                        named_tunnel_config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._require_enabled()
        return self._workflow_module.classify_tunnel_posture(
            endpoint_url=endpoint_url,
            named_tunnel_config=dict(named_tunnel_config or {}))

    @staticmethod
    def trading_posture(order_request: Mapping[str, Any] | None = None) -> dict[str, Any]:
        request = dict(order_request or {})
        excluded = str(request.get("position_id", "")) == PROTECTED_POSITION_ID
        return {"backend_default": "paper", "dispatched": False,
                "dispatch_authorized": False,
                "excluded_position_id": PROTECTED_POSITION_ID,
                "request_excluded": excluded}

    def verify_audit_chain(self) -> dict[str, Any]:
        self._require_enabled()
        with self._lock:
            return self._ledger.verify_audit_chain()

    def close(self) -> None:
        with self._lock:
            if self._ledger is not None:
                self._ledger.close()
                self._ledger = None
            self.enabled = False


__all__ = ["CoreDurableGovernanceAdapter", "DurableGovernanceAdapterError",
           "DEFAULT_CONTRACT_ROOT", "DEFAULT_LEDGER_PATH", "PROTECTED_POSITION_ID"]
