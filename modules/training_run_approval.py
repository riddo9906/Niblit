"""Read-only training proposal view and Core approval binding. Never starts runs."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from modules import approval_authority

TOOL_NAME = "training.fine_tune_run"
PRINCIPAL = "human.local_operator"
APPROVER_ROLE = "niblit.operator"
CHANNEL = "operator_ui"
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROPOSAL = REPO_ROOT / "runtime-state" / "approval-proposals" / "training-run.json"


class TrainingApprovalError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def proposal_path() -> Path:
    raw = (os.environ.get("NIBLIT_TRAINING_PROPOSAL_FILE") or "").strip()
    if not raw:
        return DEFAULT_PROPOSAL
    path = Path(raw).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _directory_hash(path: Path) -> str | None:
    if not path.is_dir():
        return None
    digest = hashlib.sha256()
    count = 0
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        rel = file.relative_to(path).as_posix()
        digest.update(rel.encode("utf-8") + b"\0")
        with file.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
        count += 1
    return digest.hexdigest() if count else None


def _read_proposal() -> tuple[dict[str, Any] | None, str | None, Path]:
    path = proposal_path()
    if not path.is_file():
        return None, None, path
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise TrainingApprovalError("proposal_invalid", f"Training proposal file is not valid JSON: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise TrainingApprovalError("proposal_invalid", "Training proposal must be a JSON object.")
    return data, hashlib.sha256(raw.encode("utf-8")).hexdigest(), path


def _resolve_dataset(proposal: dict[str, Any], proposal_file: Path) -> Path | None:
    raw = proposal.get("dataset_path") or proposal.get("dataset") or proposal.get("dataset_dir")
    if not raw:
        return None
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        candidates = [REPO_ROOT / path, proposal_file.parent / path, REPO_ROOT.parent / path]
        path = next((c for c in candidates if c.exists()), candidates[0])
    return path


def _history() -> list[dict[str, Any]]:
    rows = approval_authority.approval_history(TOOL_NAME, limit=50)
    now = time.time()
    result = []
    for row in rows:
        item = dict(row)
        status = str(item.get("status") or "pending")
        if status == "pending" and item.get("consumed_at") is None and float(item.get("expires_at") or 0) <= now:
            status = "expired"
        item["effective_status"] = status
        result.append(item)
    return result


def view() -> dict[str, Any]:
    proposal, proposal_hash, path = _read_proposal()
    history = _history()
    if proposal is None:
        return {"present": False, "proposal_path": str(path), "dataset_path": None,
                "dataset_hash": None, "proposal_hash": None, "base_model": None,
                "config": None, "config_hash": None, "expected_run_time": None,
                "proposal": None, "history": history, "read_only": True}
    dataset_path = _resolve_dataset(proposal, path)
    dataset_hash = (proposal.get("dataset_hash") or proposal.get("dataset_sha256")
                    or proposal.get("dataset_manifest_hash"))
    if not dataset_hash and dataset_path is not None:
        manifest = dataset_path / "manifest.json"
        if manifest.is_file():
            try:
                manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
                dataset_hash = manifest_data.get("dataset_hash") or manifest_data.get("sha256")
            except (OSError, ValueError):
                dataset_hash = None
        if not dataset_hash:
            dataset_hash = _directory_hash(dataset_path)
    config = proposal.get("config") if isinstance(proposal.get("config"), dict) else proposal.get("training_config")
    if not isinstance(config, dict):
        config = {k: v for k, v in proposal.items() if k not in {"dataset_path", "dataset", "dataset_dir", "dataset_hash", "dataset_sha256", "dataset_manifest_hash", "base_model", "expected_run_time", "expected_runtime", "expected_duration", "notes"}}
    config_hash = proposal.get("config_hash") or _digest(config)
    dataset_path_text = str(dataset_path) if dataset_path else None
    action = {
        "tool": TOOL_NAME, "dataset_path": dataset_path_text, "dataset_hash": dataset_hash,
        "base_model": proposal.get("base_model") or proposal.get("model"),
        "config_hash": config_hash, "proposal_hash": proposal_hash,
    }
    return {
        "present": True, "proposal_read_only": True, "proposal_path": str(path),
        "dataset_path": dataset_path_text, "dataset_hash": dataset_hash,
        "proposal_hash": proposal_hash, "base_model": action["base_model"],
        "config": config, "config_hash": config_hash,
        "expected_run_time": proposal.get("expected_run_time") or proposal.get("expected_runtime") or proposal.get("expected_duration"),
        "action_digest": approval_authority.canonical_action_digest(
            principal_id=PRINCIPAL, tool_name=TOOL_NAME,
            workspace_root=str(path.parent), action=action), "action": action,
        "proposal": proposal, "history": history, "read_only": True,
    }


def issue() -> dict[str, Any]:
    current = view()
    if not current.get("present"):
        raise TrainingApprovalError("proposal_absent", "No training proposal file exists.")
    action = current["action"]
    if not action.get("dataset_path") or not action.get("dataset_hash"):
        raise TrainingApprovalError("dataset_unbound", "Proposal does not resolve to a dataset path and hash.")
    if not action.get("config_hash") or not action.get("base_model"):
        raise TrainingApprovalError("proposal_incomplete", "Proposal needs a base model and config.")
    digest = approval_authority.canonical_action_digest(
        principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=str(proposal_path().parent), action=action)
    current["action_digest"] = digest
    for row in current["history"]:
        if row.get("effective_status") == "pending" and row.get("action_digest") == digest:
            return {"approval": row, "already_pending": True, "action_digest": digest}
        if row.get("effective_status") == "pending":
            raise TrainingApprovalError("pending_conflict", "Another training approval is pending. Deny it or let it expire first.")
    record = approval_authority.issue_approval(
        principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=str(proposal_path().parent), action=action, ttl_seconds=3600,
    )
    return {"approval": record, "already_pending": False, "action_digest": digest}


def _find_pending(approval_id: str, digest: str) -> dict[str, Any]:
    for row in _history():
        if str(row.get("id") or "") == str(approval_id):
            if row.get("action_digest") != digest:
                raise TrainingApprovalError("binding_mismatch", "Approval binding does not match the proposal.")
            if row.get("effective_status") != "pending":
                raise TrainingApprovalError("approval_not_pending", "Approval is already decided or expired.")
            return row
    raise TrainingApprovalError("approval_unknown", "Approval record not found.")


def _binding() -> tuple[dict[str, Any], str, str]:
    current = view()
    if not current.get("present"):
        raise TrainingApprovalError("proposal_absent", "No training proposal file exists.")
    action = current["action"]
    root = str(proposal_path().parent)
    digest = approval_authority.canonical_action_digest(
        principal_id=PRINCIPAL, tool_name=TOOL_NAME, workspace_root=root, action=action)
    return action, root, digest


def approve(approval_id: str, *, expected_action_digest: str, note: str = "") -> dict[str, Any]:
    action, root, digest = _binding()
    if digest != expected_action_digest:
        raise TrainingApprovalError("binding_mismatch", "Proposal changed since the approval was issued.")
    record = _find_pending(approval_id, digest)
    updated = approval_authority.approve_approval(
        approval_id=str(record["id"]), principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=root, action=action, approved_by=PRINCIPAL,
        approver_role=APPROVER_ROLE, channel=CHANNEL,
    )
    return {"approval": updated, "action_digest": digest,
            "consumed": False, "run_started": False}


def deny(approval_id: str, *, expected_action_digest: str, note: str = "") -> dict[str, Any]:
    action, root, digest = _binding()
    if digest != expected_action_digest:
        raise TrainingApprovalError("binding_mismatch", "Proposal changed since the approval was issued.")
    record = _find_pending(approval_id, digest)
    updated = approval_authority.deny_approval(
        approval_id=str(record["id"]), principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=root, action=action, denied_by=PRINCIPAL,
        denied_role=APPROVER_ROLE, channel=CHANNEL,
    )
    return {"approval": updated, "action_digest": digest, "run_started": False}
