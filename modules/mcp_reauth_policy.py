"""One-approval reconnection policy for external MCP gateways.

The gateway keeps the OAuth server, the consent gate, the principal policy and the
audit. This module only answers one narrow question at the moment a connector
creates a pending authorization request:

    May this request be approved without a second visit to /consent?

Two files in the shared data directory grant that, both written by the operator:

* ``mcp-reauth-approval.json``: one approval that covers the boot session.
* ``mcp-afk-approval.json``: the AFK switch while the operator is away.

Rules (all must hold, else the request stays pending for the operator):

1. The file is active: enabled and ``until`` is in the future.
2. The client name is in ``allow_clients``.
3. Requested authority scopes are inside ``max_scopes`` and inside the
   principal's own ceiling.
4. The access token lifetime is at or below ``max_ttl_seconds``.
5. The subject matches the configured principal of this gateway.

Every automatic approval is audited twice: ``authorize.auto_approved`` with the
rule source, then the normal ``authorize.approved`` from the provider.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from modules.data_paths import data_directory

APPROVAL_FILE = "mcp-reauth-approval.json"
AFK_FILE = "mcp-afk-approval.json"
OUTCOME_REAUTH = "auto_approved_reauth"
OUTCOME_AFK = "auto_approved_afk"
DEFAULT_BOOT_HOURS = 12
DEFAULT_AFK_HOURS = 8


def policy_dir() -> Path:
    explicit = (os.environ.get("NIBLIT_REAUTH_POLICY_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    # Each gateway has its own data directory; the policy files are shared and
    # live one level up, e.g. D:/NiblitAIOS/data/mcp-reauth-approval.json.
    return data_directory().parent


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def active_policies(now: float | None = None) -> list[tuple[str, dict]]:
    """Return the (source, policy) pairs that are live at ``now``."""
    now = time.time() if now is None else float(now)
    root = policy_dir()
    active: list[tuple[str, dict]] = []
    reauth = _load(root / APPROVAL_FILE)
    if reauth is not None and reauth.get("enabled", True) is not False:
        until = parse_time(reauth.get("until"))
        if until is not None and until > now:
            active.append(("reauth", reauth))
    afk = _load(root / AFK_FILE)
    if afk is not None and afk.get("enabled") is True:
        until = parse_time(afk.get("until"))
        if until is not None and until > now:
            active.append(("afk", afk))
    return active


def _ceiling_for(subject: str) -> set[str]:
    try:
        from modules import external_identity

        scopes = external_identity.max_scopes(subject)
    except Exception:
        return set()
    return set(str(s) for s in (scopes or []))


def evaluate(client_name: str | None, scopes: list[str], subject: str | None, *,
             now: float | None = None, ttl_seconds: int | None = None) -> dict:
    """Decide one pending authorization request. Pure read: writes nothing."""
    now = time.time() if now is None else float(now)
    if not subject or not str(subject).strip():
        return {"approved": False, "reason": "subject_missing"}
    ceiling = _ceiling_for(str(subject).strip())
    if not ceiling:
        return {"approved": False, "reason": "principal_not_configured"}
    policies = active_policies(now)
    if not policies:
        return {"approved": False, "reason": "no_active_approval"}
    name = str(client_name or "").strip().lower()
    if not name:
        return {"approved": False, "reason": "client_name_missing"}
    authority = {str(s) for s in scopes if str(s) != "offline_access"}
    if not authority:
        return {"approved": False, "reason": "no_authority_scope"}
    reason = "client_not_allowed"
    for source, policy in policies:
        allow = [str(x).strip().lower() for x in (policy.get("allow_clients") or []) if str(x).strip()]
        if not allow or name not in allow:
            continue
        max_scopes = {str(s) for s in (policy.get("max_scopes") or [])}
        if not authority <= (max_scopes & ceiling):
            reason = "scope_over_cap"
            continue
        max_ttl = policy.get("max_ttl_seconds")
        if max_ttl is not None and ttl_seconds is not None:
            try:
                if int(ttl_seconds) > int(max_ttl):
                    reason = "ttl_over_cap"
                    continue
            except (TypeError, ValueError):
                reason = "ttl_over_cap"
                continue
        outcome = OUTCOME_REAUTH if source == "reauth" else OUTCOME_AFK
        return {"approved": True, "source": source, "outcome": outcome,
                "client_name": client_name, "scopes": sorted(authority)}
    return {"approved": False, "reason": reason}


def try_auto_approve(store: Any, *, request_id: str, client_id: str,
                     client_name: str | None, scopes: list[str], subject: str | None,
                     now: float | None = None) -> dict:
    """Evaluate one pending request and audit an automatic approval.

    Never raises into the OAuth path: any error leaves the request pending.
    """
    from modules import external_oauth

    ttl = None
    try:
        ttl = int(external_oauth.access_ttl())
    except Exception:
        ttl = None
    decision = evaluate(client_name, list(scopes), subject, now=now, ttl_seconds=ttl)
    if decision.get("approved"):
        try:
            store.audit("authorize.auto_approved", client_id=client_id, subject=str(subject),
                        outcome=decision["outcome"],
                        detail={"client_name": client_name, "scopes": decision["scopes"],
                                "source": decision["source"], "request_id": request_id})
        except Exception:
            return {"approved": False, "reason": "audit_failed"}
    return decision


def write_approval(*, hours: float = DEFAULT_BOOT_HOURS, allow_clients: list[str],
                   max_scopes: list[str], max_ttl_seconds: int = 3600,
                   now: float | None = None, path: Path | None = None) -> Path:
    now = time.time() if now is None else float(now)
    target = path or (policy_dir() / APPROVAL_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {"enabled": True, "approved_at": _iso(now), "until": _iso(now + hours * 3600),
              "allow_clients": sorted({str(n).strip() for n in allow_clients if str(n).strip()}),
              "max_scopes": sorted(set(str(s) for s in max_scopes)),
              "max_ttl_seconds": int(max_ttl_seconds)}
    target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return target


def write_afk(*, enabled: bool, hours: float = DEFAULT_AFK_HOURS, allow_clients: list[str],
              max_scopes: list[str], max_ttl_seconds: int = 3600,
              now: float | None = None, path: Path | None = None) -> Path:
    now = time.time() if now is None else float(now)
    target = path or (policy_dir() / AFK_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {"enabled": bool(enabled), "updated_at": _iso(now),
              "until": _iso(now + hours * 3600) if enabled else None,
              "allow_clients": sorted({str(n).strip() for n in allow_clients if str(n).strip()}),
              "max_scopes": sorted(set(str(s) for s in max_scopes)),
              "max_ttl_seconds": int(max_ttl_seconds)}
    target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return target


def known_clients() -> list[str]:
    """Known client names from the boot approval file allow list.

    The file is read even when inactive or expired so the operator can prepare
    the allow list ahead of time. No file means no client is known.
    """
    reauth = _load(policy_dir() / APPROVAL_FILE)
    if reauth is None:
        return []
    names = reauth.get("allow_clients") or []
    if not isinstance(names, list):
        return []
    return sorted({str(n).strip() for n in names if str(n).strip()})


def pending_clients(now: float | None = None, root: Path | None = None) -> list[str]:
    """Client names with a live pending authorization request in any gateway.

    These are the clients the operator is being asked to reconnect right now, so
    they are the safe default allow list for an "approve all" action.
    """
    import sqlite3

    now = time.time() if now is None else float(now)
    base = root or policy_dir()
    names: set[str] = set()
    for db in sorted(base.glob("*/external_oauth.sqlite3")):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT c.payload FROM oauth_requests r JOIN oauth_clients c "
                "ON c.client_id = r.client_id WHERE r.status='pending' AND r.expires_at>?",
                (now,)).fetchall()
            for (payload,) in rows:
                try:
                    name = json.loads(payload).get("client_name")
                except Exception:
                    name = None
                if name:
                    names.add(str(name).strip())
            con.close()
        except Exception:
            continue
    return sorted(n for n in names if n)


def status(now: float | None = None) -> dict:
    now = time.time() if now is None else float(now)
    out: dict[str, Any] = {"policy_dir": str(policy_dir()), "now": _iso(now), "files": {}}
    for label, name in (("reauth", APPROVAL_FILE), ("afk", AFK_FILE)):
        path = policy_dir() / name
        data = _load(path)
        if data is None:
            out["files"][label] = {"present": False}
            continue
        until = parse_time(data.get("until"))
        on = (data.get("enabled", True) is not False) and until is not None and until > now
        out["files"][label] = {"present": True, "active": bool(on),
                               "until": data.get("until"), "allow_clients": data.get("allow_clients") or [],
                               "max_scopes": data.get("max_scopes") or []}
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse

    def ceiling() -> list[str]:
        try:
            from modules import external_oauth
            return list(external_oauth.max_scopes())
        except Exception:
            return []

    parser = argparse.ArgumentParser(prog="mcp_reauth_policy",
                                     description="Manage MCP connector reconnection approval files")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="show the approval files")
    for action, default_hours in (("approve-all", DEFAULT_BOOT_HOURS), ("afk-on", DEFAULT_AFK_HOURS)):
        p = sub.add_parser(action)
        p.add_argument("--hours", type=float, default=default_hours)
        p.add_argument("--clients", default="", help="comma-separated client names; default: known clients")
        p.add_argument("--max-scopes", default="", help="comma-separated scopes; default: gateway ceiling")
        p.add_argument("--max-ttl", type=int, default=3600)
    sub.add_parser("afk-off", help="turn the AFK switch off")
    args = parser.parse_args(argv)
    if args.action == "status":
        print(json.dumps(status(), indent=2))
        return 0
    if args.action == "afk-off":
        afk = policy_dir() / AFK_FILE
        afk.parent.mkdir(parents=True, exist_ok=True)
        afk.write_text(json.dumps({"enabled": False, "until": None}) + "\n", encoding="utf-8")
        print("afk off")
        return 0
    clients = [c.strip() for c in args.clients.split(",") if c.strip()] or pending_clients()
    if not clients:
        print("no pending requests; pass --clients with the names to allow")
        return 2
    scopes = [c.strip() for c in args.max_scopes.split(",") if c.strip()] or ceiling()
    if not scopes:
        print("no max scopes given and the gateway ceiling is empty")
        return 2
    if args.action == "approve-all":
        path = write_approval(hours=args.hours, allow_clients=clients, max_scopes=scopes,
                              max_ttl_seconds=args.max_ttl)
    else:
        path = write_afk(enabled=True, hours=args.hours, allow_clients=clients, max_scopes=scopes,
                         max_ttl_seconds=args.max_ttl)
    print(json.dumps(json.loads(path.read_text(encoding="utf-8")), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
