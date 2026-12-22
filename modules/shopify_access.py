"""Core read-only Shopify status and governed draft approval bridge."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_STORE_WORKSPACE = Path(r"D:/NiblitAIOS/repositories/niblit-store-workspace")
REQUIRED_SCOPES = ("write_products", "write_inventory")
SCOPE_BY_KIND = {
    "product_create": "write_products",
    "product_update": "write_products",
    "variant_price": "write_products",
    "inventory_set": "write_inventory",
}


class ShopifyAccessError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def store_workspace() -> Path:
    configured = (os.environ.get("NIBLIT_STORE_WORKSPACE") or "").strip()
    return Path(configured).expanduser() if configured else DEFAULT_STORE_WORKSPACE


def _store_modules():
    root = str(store_workspace())
    if root not in sys.path:
        sys.path.insert(0, root)
    from niblit_store_workspace.config import load_credentials
    from niblit_store_workspace.drafts import (
        compute_payload_hash, list_drafts, load_draft, reject_draft, approve_draft,
    )
    from niblit_store_workspace.shopify_reader import ShopifyReader
    from niblit_store_workspace.shopify_writer import GovernedShopifyWriter
    return load_credentials, compute_payload_hash, list_drafts, load_draft, reject_draft, approve_draft, ShopifyReader, GovernedShopifyWriter


def _reader():
    (load_credentials, _hash, _list, _load, _reject, _approve, ShopifyReader, _Writer) = _store_modules()
    credentials = load_credentials()
    return ShopifyReader(credentials), credentials


def _drafts() -> list[dict[str, Any]]:
    (_c, _h, list_drafts, load_draft, _r, _a, _R, _W) = _store_modules()
    root = store_workspace() / "drafts"
    result: list[dict[str, Any]] = []
    for entry in list_drafts(root, open_only=False):
        try:
            draft, _path = load_draft(str(entry.get("id") or ""), root)
        except Exception:
            continue
        result.append({
            "id": draft.get("id"), "kind": draft.get("kind"), "status": draft.get("status"),
            "reason": draft.get("reason"), "payload_hash": draft.get("payload_hash"),
            "payload": draft.get("payload"), "before_state": draft.get("before_state"),
            "approval": draft.get("approval"), "rejection": draft.get("rejection"),
            "apply_result": draft.get("apply_result"), "updated_at": draft.get("updated_at"),
        })
    return result


def status(*, recheck: bool = False) -> dict[str, Any]:
    reader, _credentials = _reader()
    try:
        snapshot = reader.fetch_store_snapshot()
    except Exception as exc:
        raise ShopifyAccessError("shopify_live_check_failed", f"Shopify read-only check failed: {type(exc).__name__}") from exc
    scopes = sorted(snapshot.granted_scopes)
    missing = [s for s in REQUIRED_SCOPES if s not in scopes]
    return {
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "recheck": bool(recheck),
        "read_only": True,
        "store": snapshot.shop.to_dict(),
        "granted_scopes": scopes,
        "required_scopes": list(REQUIRED_SCOPES),
        "missing_scopes": missing,
        "write_ready": not missing,
        "products": [p.to_dict() for p in snapshot.products],
        "drafts": _drafts(),
        "dev_dashboard_steps": [
            "Open dev.shopify.com and select app Niblit AIOS (app id 460164333569).",
            "Open Versions / Configuration -> Access scopes and add write_products and write_inventory.",
            "Release the new app version. Saving a draft version does not grant scopes.",
            "In the store Admin, open Apps -> Niblit AIOS and approve the updated scopes for the installation.",
            "Return here and press Recheck. No secret needs to be pasted into shopify.env.",
        ],
    }


def decide_draft(draft_id: str, decision: str, *, note: str = "", expected_payload_hash: str) -> dict[str, Any]:
    (load_credentials, compute_payload_hash, _list, load_draft, reject_draft, approve_draft, ShopifyReader, GovernedShopifyWriter) = _store_modules()
    root = store_workspace() / "drafts"
    draft, _path = load_draft(draft_id, root)
    current_hash = compute_payload_hash(str(draft.get("kind") or ""), draft.get("payload") or {}, draft.get("before_state"))
    if not expected_payload_hash or current_hash != expected_payload_hash:
        raise ShopifyAccessError("draft_hash_changed", "Draft content changed. Recheck before deciding.")
    if decision not in {"approve", "reject"}:
        raise ShopifyAccessError("decision_invalid", "Decision must be approve or reject.")
    if decision == "reject":
        updated, _ = reject_draft(draft_id, rejected_by="human.local_operator", reason=note or "Rejected in Core approvals", drafts_dir=root)
        return {"decision": "rejected", "draft_id": draft_id, "status": updated.get("status")}
    required = SCOPE_BY_KIND.get(str(draft.get("kind") or ""))
    if not required:
        raise ShopifyAccessError("draft_kind_invalid", "Unsupported draft kind.")
    credentials = load_credentials()
    reader = ShopifyReader(credentials)
    token = reader.get_access_token()
    if required not in token.scopes:
        raise ShopifyAccessError("write_scope_missing", f"The Shopify token lacks {required}. Niblit cannot grant scopes.")
    approve_draft(draft_id, approved_by="human.local_operator", note=note or "Approved in Core approvals", drafts_dir=root)
    writer = GovernedShopifyWriter(credentials, reader=reader)
    updated, apply_log, log_path = writer.apply_draft(draft_id, drafts_dir=root)
    return {
        "decision": "approved", "draft_id": draft_id, "status": updated.get("status"),
        "read_back_verified": True, "apply_log_path": str(log_path),
        "apply_log": apply_log,
    }
