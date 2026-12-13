"""Core policy decision point for Layer 8.

The PDP evaluates versioned policy data. It does not execute tools. Identity,
workspace roots and command allowlists must be supplied by trusted Core
resolvers; caller-supplied role/scope claims are deliberately ignored.
The approval consumer and audit sink are also trusted Core adapters. Never
construct this PDP from request-controlled callbacks. Without an approval
consumer, approval-required actions remain denied.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

_POLICY_PATH = Path(__file__).resolve().parents[1] / "contracts" / "governance" / "layer8-policy.v1.json"
_DESKTOP_POLICY_PATH = Path(__file__).resolve().parents[1] / "contracts" / "governance" / "desktop-tool-policy.v1.json"


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str
    obligations: list[str]
    ttl_s: int | None
    policy_version: str
    decision_id: str


class PolicyDecisionPoint:
    """Evaluate Core-resolved actions against versioned Layer 8 policy data."""

    def __init__(
        self,
        *,
        principal_resolver: Callable[[str], Mapping[str, Any]] | None = None,
        approval_consumer: Callable[..., Mapping[str, Any]] | None = None,
        audit_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        policy_path: str | Path = _POLICY_PATH,
        desktop_policy_path: str | Path = _DESKTOP_POLICY_PATH,
    ) -> None:
        self._principal_resolver = principal_resolver
        self._approval_consumer = approval_consumer
        self._audit_sink = audit_sink or _record_core_policy_audit
        self._policy_path = Path(policy_path)
        self._desktop_policy_path = Path(desktop_policy_path)
        self._policy: dict[str, Any] = {}
        self._desktop_policy: dict[str, Any] = {}
        self._load_error: str | None = None
        self._load_policies()

    def _load_policies(self) -> None:
        try:
            policy = json.loads(self._policy_path.read_text(encoding="utf-8"))
            desktop = json.loads(self._desktop_policy_path.read_text(encoding="utf-8"))
            if policy.get("contract") != "niblit.layer8-policy/1":
                raise ValueError("policy_contract_invalid")
            if policy.get("default_effect") != "deny" or policy.get("audit_required") is not True:
                raise ValueError("policy_default_not_fail_closed")
            if desktop.get("authority") != "niblit-core":
                raise ValueError("desktop_policy_authority_invalid")
            if desktop.get("denial_contract", {}).get("fail_closed") is not True:
                raise ValueError("desktop_policy_not_fail_closed")
            if not isinstance(policy.get("actions"), dict) or not isinstance(desktop.get("tools"), dict):
                raise ValueError("policy_rules_invalid")
            self._policy = policy
            self._desktop_policy = desktop
        except Exception as exc:
            self._load_error = getattr(exc, "args", ["policy_load_failed"])[0]
            self._policy = {}
            self._desktop_policy = {}

    @property
    def policy_version(self) -> str:
        return str(self._policy.get("policy_version") or "unavailable")

    @property
    def policy_digest(self) -> str:
        if not self._policy or not self._desktop_policy:
            return ""
        encoded = json.dumps(
            {"layer8": self._policy, "desktop": self._desktop_policy},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def evaluate(
        self,
        *,
        subject: str | Mapping[str, Any],
        action: str | Mapping[str, Any],
        resource: str | Mapping[str, Any] | None,
        context: Mapping[str, Any],
    ) -> Decision:
        """Return an auditable decision; never execute the requested action."""
        decision_id = str(uuid.uuid4())
        context = context if isinstance(context, Mapping) else {}
        trace_id = str(context.get("trace_id") or "").strip()
        principal_id = _principal_id(subject)
        action_name, arguments, requested_scopes = _action_parts(action)
        resource_data = _resource_parts(resource)
        reason = "policy_default_deny"
        allow = False
        ttl_s: int | None = None
        obligations = ["audit", "redact"]

        if self._load_error:
            reason = "policy_unavailable"
        elif not trace_id:
            reason = "trace_id_required"
        elif not principal_id:
            reason = "subject_required"
        elif not action_name:
            reason = "action_required"
        elif self._principal_resolver is None:
            reason = "principal_resolver_unavailable"
        else:
            try:
                resolved = self._principal_resolver(principal_id)
                if not isinstance(resolved, Mapping) or resolved.get("active") is not True:
                    raise ValueError("principal_unavailable")
                if str(resolved.get("principal_id") or principal_id) != principal_id:
                    raise ValueError("principal_mismatch")
                role, effective_scopes, role_denials = self._resolve_role(principal_id, resolved)
                if not role:
                    raise ValueError("role_unavailable")
                if any(scope not in effective_scopes for scope in requested_scopes):
                    raise ValueError("scope_not_permitted")

                global_denials = self._policy.get("global_denials", {})
                principal_denials = self._policy.get("principal_denials", {})
                global_reason = _global_denial(action_name, global_denials)
                if action_name in set(principal_denials.get(principal_id, [])):
                    reason = "principal_action_denied"
                elif global_reason:
                    reason = global_reason
                elif action_name in self._desktop_policy.get("tools", {}):
                    rule = self._desktop_policy["tools"][action_name]
                    if action_name in role_denials:
                        reason = "principal_tool_denied"
                    elif rule.get("scope") not in effective_scopes:
                        reason = "scope_not_permitted"
                    elif rule.get("read_only") is False and resolved.get("execution_enabled") is not True:
                        reason = "execution_not_enabled"
                    else:
                        path = _resource_path(resource_data)
                        roots = _roots_for_jail(rule.get("path_jail"), resolved)
                        path_ok, matched_root, path_reason = _path_within_roots(
                            path, roots, self._policy.get("workspace", {}),
                            rule.get("denied", []),
                        )
                        if rule.get("path_jail") and not path_ok:
                            reason = path_reason
                        else:
                            limit_spec = dict(rule.get("limits", {}))
                            if rule.get("command_selection"):
                                limit_spec["command_selection"] = rule["command_selection"]
                            limit_reason = _check_limits(limit_spec, context, arguments, resolved)
                            if limit_reason:
                                reason = limit_reason
                            elif rule.get("approval_required"):
                                obligations = ["require_approval", "audit", "redact"]
                                allow, reason = self._consume_approval(
                                    principal_id, action_name, matched_root, path,
                                    arguments, context,
                                    required_approver=str(rule.get("approval_actor") or ""),
                                )
                                ttl_s = int(self._policy.get("approval", {}).get("default_ttl_s", 10)) if allow else None
                                if allow:
                                    obligations = ["audit", "redact"]
                            else:
                                allow, reason = True, "policy_allow"
                                ttl_s = int(rule.get("limits", {}).get("decision_ttl_s", 15))
                else:
                    rule = self._policy.get("actions", {}).get(action_name)
                    if not isinstance(rule, Mapping):
                        reason = "unlisted_tool_denied"
                    elif rule.get("effect") == "deny":
                        reason = str(rule.get("reason") or "policy_explicit_deny")
                    elif rule.get("required_scope") and rule["required_scope"] not in effective_scopes:
                        reason = "scope_not_permitted"
                    elif rule.get("effect") in {"workspace", "approval"}:
                        path = _resource_path(resource_data)
                        roots = list(resolved.get(str(rule.get("root_field") or ""), []) or [])
                        path_ok, matched_root, path_reason = _path_within_roots(
                            path, roots, self._policy.get("workspace", []), [],
                        )
                        if not path_ok:
                            reason = path_reason
                        elif rule.get("effect") == "approval":
                            obligations = ["require_approval", "audit", "redact"]
                            limit_reason = _check_limits(
                                {"command_selection": rule.get("command_selection")},
                                context, arguments, resolved,
                            )
                            if limit_reason:
                                reason = limit_reason
                            else:
                                allow, reason = self._consume_approval(
                                    principal_id, action_name, matched_root, path,
                                    arguments, context,
                                    required_approver=str(rule.get("approval_actor") or ""),
                                )
                                if allow:
                                    obligations = ["audit", "redact"]
                                ttl_s = int(rule.get("ttl_s") or self._policy.get("approval", {}).get("default_ttl_s", 10)) if allow else None
                        else:
                            allow, reason = True, "workspace_policy_allow"
                            ttl_s = int(rule.get("ttl_s", 15))
                    elif rule.get("effect") == "paper_only":
                        if str(resolved.get("trading_mode") or "").lower() != "paper":
                            reason = "paper_mode_required"
                        else:
                            allow, reason = True, "paper_mode_allow"
                            ttl_s = int(rule.get("ttl_s", 5))
                    elif rule.get("effect") == "allow":
                        allow, reason = True, "policy_allow"
                        ttl_s = int(rule.get("ttl_s", 30))
                    else:
                        reason = "unrecognized_policy_effect"
            except Exception as exc:
                code = getattr(exc, "code", None)
                reason = _safe_reason(str(code)) if code else "policy_evaluation_failed"

        event = {
            "event_id": "evt-" + decision_id,
            "decision_id": decision_id,
            "trace_id": trace_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "subject": principal_id or "unresolved",
            "action": action_name or "unresolved",
            "resource_ref": "sha256:" + _digest({"path": _resource_path(resource_data)})[:32],
            "decision": "allow" if allow else "deny",
            "reason": reason,
            "obligations": obligations,
            "argument_digest": _digest(arguments),
        }
        try:
            self._audit_sink(event)
        except Exception:
            allow = False
            reason = "audit_unavailable"
            ttl_s = None
            obligations = ["audit"]
        return Decision(
            allow=allow, reason=reason, obligations=obligations,
            ttl_s=ttl_s if allow else None,
            policy_version=self.policy_version, decision_id=decision_id,
        )

    def _resolve_role(
        self, principal_id: str, resolved: Mapping[str, Any]
    ) -> tuple[str, set[str], set[str]]:
        role = str(resolved.get("role") or "").strip()
        role_rules = self._desktop_policy.get("role_rules", {})
        rule = role_rules.get(principal_id, role_rules.get(role))
        if isinstance(rule, list):
            policy_scopes = set(str(value) for value in rule)
            denied: set[str] = set()
        elif isinstance(rule, Mapping):
            role = str(rule.get("role") or role)
            policy_scopes = set(str(value) for value in rule.get("scopes", []))
            denied = set(str(value) for value in rule.get("deny", []))
        else:
            return "", set(), set()
        extensions = self._policy.get("role_scope_extensions", {}).get(role, [])
        policy_scopes.update(str(value) for value in extensions)
        trusted_scopes = resolved.get("scopes")
        if not isinstance(trusted_scopes, (list, tuple, set, frozenset)):
            return "", set(), set()
        effective = policy_scopes.intersection(str(value) for value in trusted_scopes)
        return role, effective, denied

    def _consume_approval(
        self, principal_id: str, tool_name: str, workspace_root: str | None,
        path: str, arguments: Mapping[str, Any], context: Mapping[str, Any],
        required_approver: str = "",
    ) -> tuple[bool, str]:
        approval_id = str(context.get("approval_id") or "").strip()
        if not approval_id:
            return False, "approval_required"
        if not workspace_root:
            return False, "approval_workspace_unavailable"
        if self._approval_consumer is None:
            return False, "approval_authority_integration_unavailable"
        binding = dict(arguments)
        if path:
            existing = binding.get("target_path")
            if existing and _normal_path(str(existing)) != _normal_path(path):
                return False, "approval_target_mismatch"
            binding["target_path"] = path
        try:
            result = self._approval_consumer(
                approval_id=approval_id,
                principal_id=principal_id,
                tool_name=str(context.get("approval_tool_name") or tool_name),
                workspace_root=workspace_root,
                action=binding,
            )
        except Exception as exc:
            code = getattr(exc, "code", None)
            return False, _safe_reason(str(code)) if code else "approval_refused"
        if not isinstance(result, Mapping) or result.get("consumed") is not True:
            return False, "approval_not_consumed"
        # The policy's approval_actor names the required human authority class.
        # The trusted Core approval transition records the concrete human
        # identity; the channel proves this was a supported operator surface.
        if required_approver and str(result.get("approver_role") or "") != "niblit.operator":
            return False, "human_approver_evidence_unavailable"
        if not str(result.get("approved_by") or "").strip():
            return False, "human_approver_identity_unavailable"
        if str(result.get("channel") or "") not in {
            "desktop", "phone", "operator_ui", "signed_operator",
        }:
            return False, "human_approval_channel_unavailable"
        return True, "approval_consumed"


def _principal_id(subject: str | Mapping[str, Any]) -> str:
    if isinstance(subject, Mapping):
        return str(subject.get("principal_id") or subject.get("id") or "").strip()
    return str(subject or "").strip()


def _action_parts(action: str | Mapping[str, Any]) -> tuple[str, dict[str, Any], set[str]]:
    if isinstance(action, Mapping):
        name = str(action.get("tool_name") or action.get("name") or "").strip()
        arguments = action.get("arguments") or {}
        scopes = action.get("scopes") or []
    else:
        name, arguments, scopes = str(action or "").strip(), {}, []
    if not isinstance(arguments, Mapping) or not isinstance(scopes, (list, tuple, set, frozenset)):
        return "", {}, set()
    return name, dict(arguments), {str(scope) for scope in scopes}


def _resource_parts(resource: str | Mapping[str, Any] | None) -> dict[str, Any]:
    if isinstance(resource, Mapping):
        return dict(resource)
    return {"path": str(resource or "")}


def _resource_path(resource: Mapping[str, Any]) -> str:
    return str(resource.get("path") or resource.get("target_path") or "").strip()


def _roots_for_jail(jail: str | None, resolved: Mapping[str, Any]) -> list[str]:
    if jail == "registered_workspace_roots":
        key = "registered_workspace_roots"
    elif jail == "explicitly_approved_workspace_roots":
        key = "approved_workspace_roots"
    else:
        return []
    values = resolved.get(key, [])
    return [str(value) for value in values] if isinstance(values, (list, tuple, set)) else []


def _normal_path(value: str) -> str:
    return os.path.normcase(str(Path(value).expanduser().resolve(strict=False)))


def _path_within_roots(
    path: str, roots: list[str], workspace_policy: Mapping[str, Any],
    tool_denials: list[str],
) -> tuple[bool, str | None, str]:
    if not path:
        return False, None, "resource_path_required"
    if workspace_policy.get("reject_parent_segments", True):
        if ".." in path.replace("\\", "/").split("/"):
            return False, None, "path_traversal_denied"
    components = [part for part in path.replace("\\", "/").split("/") if part]
    patterns = list(workspace_policy.get("deny_path_components", [])) + list(tool_denials or [])
    for component in components:
        if any(fnmatch.fnmatchcase(component.lower(), str(pattern).lower()) for pattern in patterns):
            return False, None, "protected_resource_denied"
    candidate = _normal_path(path)
    for root in roots:
        try:
            normalized_root = _normal_path(root)
            if os.path.commonpath([candidate, normalized_root]) == normalized_root:
                return True, str(Path(root).resolve(strict=False)), "workspace_allow"
        except (OSError, ValueError):
            continue
    return False, None, "resource_outside_workspace"


def _check_limits(
    limits: Mapping[str, Any], context: Mapping[str, Any],
    arguments: Mapping[str, Any], resolved: Mapping[str, Any],
) -> str | None:
    checks = (
        ("max_bytes", "requested_bytes"),
        ("max_entries", "requested_entries"),
        ("timeout_seconds_max", "timeout_seconds"),
        ("output_chars_max", "output_chars"),
        ("max_argv", "argv_count"),
    )
    for maximum_key, requested_key in checks:
        maximum = limits.get(maximum_key)
        requested = context.get(requested_key, arguments.get(requested_key))
        if maximum is not None and requested is not None:
            try:
                if int(requested) > int(maximum):
                    return "resource_limit_exceeded"
            except (TypeError, ValueError):
                return "resource_limit_invalid"
    if limits.get("command_selection") == "server_side_command_id_allowlist_only":
        command_id = str(arguments.get("command_id") or "").strip()
        allowed_ids = resolved.get("server_allowed_command_ids", [])
        if not isinstance(allowed_ids, (list, tuple, set, frozenset)):
            return "command_allowlist_unavailable"
        if not command_id or command_id not in allowed_ids:
            return "command_id_not_allowlisted"
    return None


def _global_denial(action_name: str, rules: Mapping[str, str]) -> str | None:
    if action_name in rules:
        return str(rules[action_name])
    for pattern, reason in rules.items():
        if pattern.endswith(".*") and action_name.startswith(pattern[:-1]):
            return str(reason)
    return None


def _digest(value: Mapping[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_reason(value: str) -> str:
    safe = "".join(ch for ch in str(value) if ch.isalnum() or ch in "_.-")
    return safe[:100] or "policy_evaluation_failed"


def _record_core_policy_audit(event: Mapping[str, Any]) -> None:
    from modules import capability_registry
    registry = capability_registry.get_capability_registry()
    registry.record_execution(
        tool_id="core.policy.decision",
        status=str(event.get("decision") or "deny"),
        trace_id=str(event.get("trace_id") or ""),
        workspace_id=str(event.get("resource_ref") or ""),
        actor_id=str(event.get("subject") or "unresolved"),
        error=None,
    )
    payload = json.dumps(dict(event), sort_keys=True, separators=(",", ":"), default=str)
    registry.record_audit(
        "core.policy.decision",
        str(event.get("action") or "unresolved"),
        str(event.get("decision") or "deny"),
        payload,
    )


__all__ = ["Decision", "PolicyDecisionPoint"]
