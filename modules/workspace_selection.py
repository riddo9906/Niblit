"""Validated designated-workspace selection for governed desktop workflows.

This module resolves configuration only. Callers must still obtain Core
principal, capability, approval and audit decisions before any side effect.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

CONTRACT = "niblit.workspace-selection/1"
DEFAULT_SETTINGS_PATH = Path(__file__).resolve().parents[1] / "config" / "workspace_selection.v1.json"
FALLBACK_WORKSPACE = "code"
FALLBACK_ROOT = "niblit-core"
WORKSPACES = frozenset({
    "chat", "code", "architecture", "research", "planning", "market",
    "command", "learning", "business", "construction", "creativity",
    "ui", "integrations", "bountyforge",
})
def _default_roots() -> dict[str, Path]:
    """Resolve workspace roots portably; env overrides keep machines distinct."""
    repo_root = Path(__file__).resolve().parents[1]
    raw_aios = os.environ.get("NIBLIT_AIOS_ROOT", "").strip()
    aios = Path(raw_aios).expanduser() if raw_aios else repo_root.parents[1]
    roots = {
        "niblit-core": repo_root,
        "niblit-cloud": aios / "repositories" / "niblit-cloud-server",
        "niblit-lean": aios / "repositories" / "niblit-lean-algos",
        "niblit-gemini": aios / "integrations" / "niblit-gemini-mcp",
        "niblit-ui": aios / "repositories" / "niblit-ui",
        "niblit-integrations": aios / "integrations",
        "bountyforge": Path(os.environ.get(
            "NIBLIT_BOUNTYFORGE_ROOT", str(aios.parent / "BountyForge")
        )).expanduser(),
        # General user files share the runtime descriptor's designated workspace.
        "niblit-workspace": Path(os.environ.get(
            "NIBLIT_WORKSPACE_ROOT", str(aios / "workspace")
        )).expanduser(),
    }
    raw_overrides = os.environ.get("NIBLIT_WORKSPACE_ROOTS", "").strip()
    if raw_overrides:
        try:
            overrides = json.loads(raw_overrides)
        except ValueError:
            overrides = {}
        if isinstance(overrides, dict):
            for root_id, value in overrides.items():
                if root_id in roots and isinstance(value, str) and value.strip():
                    roots[root_id] = Path(value).expanduser()
    return roots


ROOTS = _default_roots()
PRECEDENCE = (
    "explicit_step_or_tool", "session_default", "client_profile_default",
    "persisted_default", "governed_fallback",
)
COMMAND_PROFILES = frozenset({
    "git_status", "git_diff", "git_log", "pytest", "pytest_collect",
    "python_version", "python_script", "node_version", "cargo_check",
    "go_version", "rg", "workspace_command",
})


class WorkspaceSelectionError(ValueError):
    """Invalid workspace or root selection; callers must deny, not fall back."""


def default_settings() -> dict[str, Any]:
    return {
        "contract": CONTRACT,
        "version": 1,
        "default_workspace": FALLBACK_WORKSPACE,
        "active_root_id": FALLBACK_ROOT,
        "pinned_root_ids": list(ROOTS),
        "allowed_root_ids": list(ROOTS),
        "selection_precedence": list(PRECEDENCE),
        "workspace_roots": {
            "code": "niblit-core", "architecture": "niblit-core",
            "research": "niblit-cloud", "planning": "niblit-workspace",
            "market": "niblit-lean", "command": "niblit-core",
            "chat": "niblit-workspace", "learning": "niblit-workspace",
            "business": "niblit-workspace", "construction": "niblit-workspace",
            "creativity": "niblit-workspace",
            "ui": "niblit-ui", "integrations": "niblit-integrations",
            "bountyforge": "bountyforge",
        },
        "limits": {
            "max_read_lines": 1000,
            "max_read_bytes": 1048576,
            "max_directory_entries": 500,
            "max_command_timeout_seconds": 120,
            "max_command_output_chars": 40000,
            "max_command_args": 32,
        },
        "allowed_command_profiles_by_workspace": {
            "code": sorted(COMMAND_PROFILES),
            "architecture": ["git_status", "git_diff", "git_log", "pytest_collect",
                             "python_version", "rg"],
            "research": ["rg"],
            "planning": [],
            "market": [],
            "command": sorted(COMMAND_PROFILES),
            "chat": ["workspace_command"], "learning": [], "business": [],
            "construction": [], "creativity": [],
        },
        "allowed_command_profiles_by_role": {
            "niblit.operator": sorted(COMMAND_PROFILES),
            "niblit.engineering_operator": sorted(COMMAND_PROFILES),
            "niblit.external_agent": [],
        },
        "dirty_tree_policy": {
            "preserve_uncommitted": True,
            "preserve_untracked": True,
            "forbid_reset_clean_stash_checkout": True,
            "forbid_stage_commit_without_operator_authorization": True,
        },
        "approval_binding": {
            "observed_current_binding": "tool_name_ttl_single_use",
            "target_and_argument_digest_binding": "not_implemented",
            "required_before_mutation_enablement": True,
        },
    }


def validate_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(settings, Mapping) or settings.get("contract") != CONTRACT:
        raise WorkspaceSelectionError("workspace_settings_contract_invalid")
    value = dict(settings)
    expected_keys = {
        "contract", "version", "default_workspace", "active_root_id",
        "pinned_root_ids", "allowed_root_ids", "selection_precedence",
        "workspace_roots", "limits", "allowed_command_profiles_by_workspace",
        "allowed_command_profiles_by_role", "dirty_tree_policy", "approval_binding",
    }
    if set(value) != expected_keys:
        raise WorkspaceSelectionError("workspace_settings_fields_invalid")
    if value.get("version") != 1:
        raise WorkspaceSelectionError("workspace_settings_version_unsupported")
    if value.get("default_workspace") not in WORKSPACES:
        raise WorkspaceSelectionError("workspace_default_not_allowed")
    allowed = value.get("allowed_root_ids")
    pinned = value.get("pinned_root_ids")
    if (not isinstance(allowed, list) or not allowed
            or len(allowed) != len(set(allowed))
            or any(root not in ROOTS for root in allowed)
            or not isinstance(pinned, list)
            or len(pinned) != len(set(pinned))
            or any(root not in allowed for root in pinned)
            or value.get("active_root_id") not in pinned):
        raise WorkspaceSelectionError("workspace_root_policy_invalid")
    if value.get("selection_precedence") != list(PRECEDENCE):
        raise WorkspaceSelectionError("workspace_precedence_invalid")
    workspace_roots = value.get("workspace_roots")
    if (not isinstance(workspace_roots, Mapping)
            or any(workspace not in WORKSPACES or root not in allowed
                   for workspace, root in workspace_roots.items())):
        raise WorkspaceSelectionError("workspace_root_mapping_invalid")
    limits = value.get("limits")
    if not isinstance(limits, Mapping) or set(limits) != {
        "max_read_lines", "max_read_bytes", "max_directory_entries",
        "max_command_timeout_seconds", "max_command_output_chars", "max_command_args",
    }:
        raise WorkspaceSelectionError("workspace_limits_invalid")
    bounds = {
        "max_read_lines": (1, 10000), "max_read_bytes": (1024, 1048576),
        "max_directory_entries": (1, 500), "max_command_timeout_seconds": (1, 120),
        "max_command_output_chars": (1024, 40000), "max_command_args": (1, 32),
    }
    for key, (low, high) in bounds.items():
        number = limits.get(key)
        if isinstance(number, bool) or not isinstance(number, int) or not low <= number <= high:
            raise WorkspaceSelectionError(f"workspace_limit_invalid:{key}")
    by_workspace = value.get("allowed_command_profiles_by_workspace")
    by_role = value.get("allowed_command_profiles_by_role")
    if not isinstance(by_workspace, Mapping) or not isinstance(by_role, Mapping):
        raise WorkspaceSelectionError("workspace_command_policy_invalid")
    if any(key not in WORKSPACES for key in by_workspace):
        raise WorkspaceSelectionError("workspace_command_policy_invalid")
    if any(key not in {"niblit.operator", "niblit.engineering_operator", "niblit.external_agent"}
           for key in by_role):
        raise WorkspaceSelectionError("workspace_command_policy_invalid")
    for collection in (by_workspace, by_role):
        for key, profiles in collection.items():
            if (not isinstance(profiles, list)
                    or any(profile not in COMMAND_PROFILES for profile in profiles)
                    or len(profiles) != len(set(profiles))):
                raise WorkspaceSelectionError(f"workspace_command_policy_invalid:{key}")
    dirty = value.get("dirty_tree_policy")
    dirty_keys = {
        "preserve_uncommitted", "preserve_untracked", "forbid_reset_clean_stash_checkout",
        "forbid_stage_commit_without_operator_authorization",
    }
    if (not isinstance(dirty, Mapping) or set(dirty) != dirty_keys
            or any(dirty.get(key) is not True for key in dirty_keys)):
        raise WorkspaceSelectionError("dirty_tree_policy_must_preserve")
    approval = value.get("approval_binding")
    if (not isinstance(approval, Mapping)
            or set(approval) != {"observed_current_binding", "target_and_argument_digest_binding",
                                 "required_before_mutation_enablement"}
            or approval.get("observed_current_binding") != "tool_name_ttl_single_use"
            or approval.get("target_and_argument_digest_binding") != "not_implemented"
            or approval.get("required_before_mutation_enablement") is not True):
        raise WorkspaceSelectionError("approval_binding_gap_must_remain_visible")
    return value


def load_workspace_settings(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path) if path else DEFAULT_SETTINGS_PATH
    if not source.exists():
        return default_settings()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspaceSelectionError("workspace_settings_unreadable") from exc
    return validate_settings(payload)


def save_workspace_settings(settings: Mapping[str, Any],
                            path: str | Path | None = None) -> dict[str, Any]:
    validated = validate_settings(settings)
    destination = Path(path) if path else DEFAULT_SETTINGS_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=destination.name + ".", suffix=".tmp",
                                     dir=str(destination.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(validated, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return validated


def command_profile_allowed(settings: Mapping[str, Any], role: str,
                             workspace_id: str, command_id: str) -> bool:
    policy = validate_settings(settings)
    role_profiles = set(policy["allowed_command_profiles_by_role"].get(role, []))
    workspace_profiles = set(policy["allowed_command_profiles_by_workspace"].get(workspace_id, []))
    return command_id in role_profiles & workspace_profiles


def resolve_workspace_selection(
    settings: Mapping[str, Any] | None = None, *,
    explicit_workspace_id: str | None = None,
    explicit_root_id: str | None = None,
    session_default_workspace: str | None = None,
    session_default_root_id: str | None = None,
    client_profile_default_workspace: str | None = None,
    client_profile_default_root_id: str | None = None,
    profile_allowed_root_ids: list[str] | None = None,
    principal_allowed_root_ids: list[str] | None = None,
) -> dict[str, str]:
    policy = validate_settings(settings or default_settings())

    def choose(*values: tuple[str | None, str]) -> tuple[str, str]:
        for candidate, source in values:
            if candidate is not None:
                return candidate, source
        raise WorkspaceSelectionError("governed_fallback_missing")

    workspace_id, workspace_source = choose(
        (explicit_workspace_id, "explicit_step_or_tool"),
        (session_default_workspace, "session_default"),
        (client_profile_default_workspace, "client_profile_default"),
        (str(policy["default_workspace"]), "persisted_default"),
        (FALLBACK_WORKSPACE, "governed_fallback"),
    )
    if workspace_id not in WORKSPACES:
        raise WorkspaceSelectionError("workspace_not_allowed")

    persisted_workspace_root = str(
        policy.get("workspace_roots", {}).get(workspace_id)
        or policy["active_root_id"]
    )
    root_id, root_source = choose(
        (explicit_root_id, "explicit_step_or_tool"),
        (session_default_root_id, "session_default"),
        (client_profile_default_root_id, "client_profile_default"),
        (persisted_workspace_root, "persisted_workspace_mapping"),
        (str(policy["active_root_id"]), "persisted_default"),
        (FALLBACK_ROOT, "governed_fallback"),
    )
    allowed = set(policy["allowed_root_ids"]) & set(policy["pinned_root_ids"])
    if profile_allowed_root_ids is not None:
        allowed &= set(profile_allowed_root_ids)
    if principal_allowed_root_ids is not None:
        allowed &= set(principal_allowed_root_ids)
    if root_id not in ROOTS or root_id not in allowed:
        raise WorkspaceSelectionError("workspace_root_not_permitted")
    return {
        "workspace_id": workspace_id,
        "workspace_source": workspace_source,
        "root_id": root_id,
        "root_source": root_source,
        "root_path": str(ROOTS[root_id]),
    }


def resolve_workspace_path(root_id: str, relative_path: str,
                           allowed_root_ids: list[str] | None = None) -> Path:
    if root_id not in ROOTS:
        raise WorkspaceSelectionError("workspace_root_unknown")
    if allowed_root_ids is not None and root_id not in allowed_root_ids:
        raise WorkspaceSelectionError("workspace_root_not_permitted")
    if not isinstance(relative_path, str) or not relative_path or Path(relative_path).is_absolute():
        raise WorkspaceSelectionError("workspace_relative_path_required")
    root = ROOTS[root_id].resolve()
    candidate = (root / relative_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise WorkspaceSelectionError("workspace_path_outside_root") from exc
    return candidate
