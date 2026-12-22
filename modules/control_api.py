"""Core control plane API: the backend the Desktop Control Plane already calls.

Ownership: Core owns application orchestration, so runtime/service/model
inspection and the operational record live here. Cloud keeps ownership of the
llama.cpp process and Lean keeps ownership of computation; this module *observes*
them over their real HTTP contracts and never pretends a service is healthy
because a process exists.

Boundaries:

* **Authentication.** When ``NIBLIT_CONTROL_API_TOKEN`` is set every request must
  present it as a bearer token. When it is unset the API accepts loopback only,
  and a browser request must come from a known local UI origin — the same
  local-operator boundary Core's trading routes already use.
* **Authorisation.** Reads and controls are separated. Controls are refused when
  ``NIBLIT_CONTROL_READ_ONLY=1``. Model load/unload is refused here because the
  process is Cloud's to own; the refusal names the real owner instead of
  faking a successful load.
* **Evidence.** Each control appends to an append-only JSONL audit log with the
  observed outcome. Health details come from live probes with latency.
* **Honesty.** A probe failure is reported as ``unavailable`` with the reason.
  Nothing is cached into a "healthy" state.

Model files are discovered on disk (GGUF), so identity is real: path, size,
SHA-256 (on verify) and quantisation parsed from the filename.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlparse, urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

CONTRACT = "niblit.control-api/1"
ROUTER_PREFIX = "/control"

TOKEN_ENV = "NIBLIT_CONTROL_API_TOKEN"
READ_ONLY_ENV = "NIBLIT_CONTROL_READ_ONLY"
#: Comma-separated host names that may reach the control API without a bearer
#: token through a trusted reverse proxy (for example a private tailnet name).
#: Empty by default: an installation that sets it opts in explicitly, and every
#: other installation keeps the strict loopback boundary.
TRUSTED_HOSTS_ENV = "NIBLIT_CONTROL_TRUSTED_HOSTS"
LEAN_ENV = "NIBLIT_LEAN_ANALYSIS_URL"
CLOUD_ENV = "NIBLIT_CLOUD_URL"
DEFAULT_LEAN_URL = "http://127.0.0.1:8792"
DEFAULT_CLOUD_URL = "http://127.0.0.1:8791"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
#: Fallback only. The guarded-read origin set is Core's own CORS resolution
#: (``server._resolve_cors_origins``, fed by ``NIBLIT_UI_ORIGINS``), so an
#: origin the CORS middleware allows is not refused here. These values apply
#: only when that resolution returns nothing, so nothing that works today stops.
UI_ORIGINS = {
    "http://127.0.0.1:5173", "http://localhost:5173",
    "http://127.0.0.1:4173", "http://localhost:4173",
    "http://127.0.0.1:5000", "http://localhost:5000",
    "tauri://localhost", "http://tauri.localhost", "https://tauri.localhost",
    # The Android Authenticator serves its mirrored bundle from this fixed
    # origin, so its guarded reads must be accepted here as well as in CORS.
    "https://niblit.local",
}

_RESOLVE_CORS_ORIGINS: Callable[[], list[str]] | None = None


def _ui_origins() -> set[str]:
    """Origins a guarded read accepts: Core's CORS resolution, imported once."""
    global _RESOLVE_CORS_ORIGINS
    if _RESOLVE_CORS_ORIGINS is None:
        from server import _resolve_cors_origins as resolver

        _RESOLVE_CORS_ORIGINS = resolver
    try:
        resolved = {origin.strip() for origin in _RESOLVE_CORS_ORIGINS() if origin and origin.strip()}
    except Exception:
        resolved = set()
    return resolved or set(UI_ORIGINS)


router = APIRouter(prefix=ROUTER_PREFIX, tags=["control"])


#: Provider availability is probed through the existing LLM manager, which can
#: touch a local adapter. The desktop inspector polls it, so one short-lived
#: cache keeps a read-only view from re-probing on every render.
_PROVIDERS_CACHE_TTL = 30.0
_PROVIDERS_CACHE: dict[str, Any] | None = None
_PROVIDERS_LOCK = threading.Lock()
_PROVIDER_ORDER = ("hf", "anthropic", "qwen", "llama3", "ruflo")
_TUNNEL_DOMAIN_SUFFIXES = (".trycloudflare.com", ".cfargotunnel.com", ".ts.net")


# ── state helpers ────────────────────────────────────────────────────────────
def data_dir() -> Path:
    base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_file() -> Path:
    return data_dir() / "control_state.json"


def _audit_file() -> Path:
    return data_dir() / "control_audit.jsonl"


class StateStore:
    """Small persisted operator state: model enablement, roles, toggles."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or _state_file())
        self._lock = threading.RLock()

    def read(self) -> dict[str, Any]:
        with self._lock:
            if not self.path.exists():
                return {}
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # A corrupt operator state is reported, not silently replaced.
                return {"_error": "control_state.json is not readable JSON"}

    def write(self, document: Mapping[str, Any]) -> None:
        with self._lock:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(document, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(temporary, self.path)

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._lock:
            document = self.read()
            document.pop("_error", None)
            document.update(changes)
            self.write(document)
            return document


class AuditLog:
    """Append-only operational record. Never rewritten, never truncated."""

    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path or _audit_file())
        self.clock = clock
        self._lock = threading.Lock()

    def append(self, *, actor: str, action: str, target: str,
               outcome: str, detail: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            entry = {
                "seq": self._next_seq(),
                "at": _iso(self.clock()),
                "actor": actor,
                "action": action,
                "target": target,
                "outcome": outcome,
                "detail": dict(detail or {}),
            }
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
            return entry

    def _next_seq(self) -> int:
        if not self.path.exists():
            return 1
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 8192))
                tail = handle.read().decode("utf-8", "replace").strip().splitlines()
            last = json.loads(tail[-1]) if tail else {}
            return int(last.get("seq", 0)) + 1
        except (OSError, ValueError, IndexError):
            return int(time.time() * 1000)

    def entries(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries: list[dict[str, Any]] = []
        for line in lines[-max(1, min(limit, 1000)):]:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        return list(reversed(entries))


def _iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _provider_status() -> dict[str, Any]:
    """Normalised LLM provider availability, observed rather than assumed.

    The provider manager owns probing and lazy wiring; this function reshapes
    its report and caches it briefly. An unavailable provider carries the
    manager's own flag result, never an inferred cause, and a probe failure is
    reported as a failure so a broken adapter cannot look like a healthy fleet.
    """
    global _PROVIDERS_CACHE
    now = time.time()
    with _PROVIDERS_LOCK:
        cached = _PROVIDERS_CACHE
        if cached is not None and now - cached["at"] < _PROVIDERS_CACHE_TTL:
            return dict(cached["payload"])
    try:
        from modules.llm_provider_manager import get_llm_provider_manager

        raw = get_llm_provider_manager().status()
        entries = []
        for name in _PROVIDER_ORDER:
            available = bool(raw.get(name))
            entries.append({
                "provider": name,
                "available": available,
                "reason": None if available else "unavailable",
                "model": raw.get(f"{name}_model") if available else None,
            })
        payload = {
            "contract": CONTRACT,
            "active": raw.get("active"),
            "providers": entries,
            "available": sum(1 for entry in entries if entry["available"]),
            "total": len(entries),
            "probed_at": _iso(now),
        }
        with _PROVIDERS_LOCK:
            _PROVIDERS_CACHE = {"at": now, "payload": payload}
        return dict(payload)
    except Exception as exc:  # report the failure; never fabricate availability
        return {
            "contract": CONTRACT,
            "active": None,
            "providers": [],
            "available": 0,
            "total": 0,
            "probed_at": _iso(now),
            "error": f"{type(exc).__name__}: {exc}",
        }


def _provider_summary() -> dict[str, Any]:
    payload = _provider_status()
    summary: dict[str, Any] = {
        "state": "unavailable" if payload.get("error") else "reported",
        "active": payload.get("active"),
        "available": payload.get("available", 0),
        "total": payload.get("total", 0),
        "probed_at": payload.get("probed_at"),
    }
    if payload.get("error"):
        summary["detail"] = payload["error"]
    return summary


def _classify_mcp_endpoint(url: str) -> dict[str, Any]:
    """Classify one declared MCP URL without re-exposing its query or userinfo."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return {"scheme": None, "host": None, "kind": "invalid", "path": None}
    host = (parts.hostname or "").lower()
    if not host:
        kind = "invalid"
    elif host in LOOPBACK_HOSTS:
        kind = "loopback"
    elif host.endswith(_TUNNEL_DOMAIN_SUFFIXES):
        kind = "tunnel"
    else:
        kind = "remote"
    return {"scheme": parts.scheme.lower() or None, "host": host or None,
            "kind": kind, "path": parts.path or "/"}


def _declared_mcp_endpoints(workspace: Path | None = None) -> list[dict[str, Any]]:
    """Read the agent workspaces' declared MCP servers, if they are present."""
    base = workspace if workspace is not None else Path(__file__).resolve().parents[3]
    found: list[dict[str, Any]] = []
    for folder, filename in ((".agents", "mcp.json"), (".vscode", "mcp.json")):
        path = base / folder / filename
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        servers = raw.get("mcpServers", raw.get("servers"))
        if not isinstance(servers, dict):
            continue
        for server_id, config in servers.items():
            if not isinstance(config, dict):
                continue
            url = config.get("url") or config.get("serverUrl")
            if not isinstance(url, str) or not url.strip():
                continue
            found.append({"server_id": str(server_id), "source": f"{folder}/{filename}",
                          **_classify_mcp_endpoint(url.strip())})
    return found


def _endpoint_posture(declared: list[dict[str, Any]], gateway_url: str,
                      http_status: int | None) -> dict[str, Any]:
    """Compare declared MCP endpoints with the live loopback gateway probe."""
    reachable = http_status == 200
    flags = []
    if any(item["kind"] == "loopback" for item in declared) and not reachable:
        flags.append("declared_loopback_not_reachable")
    if any(item["kind"] == "tunnel" for item in declared) and not reachable:
        flags.append("declared_tunnel_without_loopback_listener")
    return {
        "declared": declared,
        "counts": {kind: sum(1 for item in declared if item["kind"] == kind)
                   for kind in ("loopback", "tunnel", "remote", "invalid")},
        "gateway_probe": {"url": gateway_url + "/mcp", "reachable": reachable},
        "mismatch_flags": flags,
    }


# ── access control ───────────────────────────────────────────────────────────
def _trusted_hosts() -> set[str]:
    """Explicitly allowlisted hosts for token-less proxy access (empty default)."""
    raw = (os.environ.get(TRUSTED_HOSTS_ENV) or "").strip()
    if not raw:
        return set()
    return {item.strip().strip("[]").lower() for item in raw.split(",") if item.strip()}


def _actor(request: Request) -> str:
    supplied = request.headers.get("x-niblit-actor", "").strip()
    return supplied[:80] if supplied else "local-operator"


def guard(request: Request, *, mutation: bool = False) -> None:
    """Authenticate and authorise one control request."""
    token = (os.environ.get(TOKEN_ENV) or "").strip()
    if token:
        header = request.headers.get("authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.strip(), token):
            raise HTTPException(401, detail={"code": "control_auth_required",
                                             "detail": "A valid control API bearer token is required."})
    else:
        trusted = _trusted_hosts()
        host = (request.headers.get("host") or "").split(":")[0].strip().lower()
        if host not in LOOPBACK_HOSTS and host not in trusted:
            raise HTTPException(403, detail={"code": "loopback_required",
                                             "detail": "The control API is loopback-only without a token."})
        origin = request.headers.get("origin")
        known_origins = _ui_origins()
        if origin is not None and "*" not in known_origins and origin not in known_origins:
            parsed_origin = urlparse(origin)
            origin_host = (parsed_origin.hostname or "").strip().lower()
            request_host = (request.headers.get("host") or "").strip().lower()
            # A page Core serves itself (for example /collab) is same-origin.
            # Accept it only when the Origin host and port equal the request Host
            # and that host is loopback or explicitly trusted; foreign origins
            # still fail closed with origin_refused.
            same_origin = bool(
                origin_host in LOOPBACK_HOSTS | trusted
                and parsed_origin.scheme in ("http", "https")
                and parsed_origin.netloc.strip().lower() == request_host
            )
            if origin_host not in trusted and not same_origin:
                raise HTTPException(403, detail={"code": "origin_refused",
                                                 "detail": f"Origin {origin} is not a known Niblit UI origin."})
    if mutation and (os.environ.get(READ_ONLY_ENV) or "").strip() in ("1", "true", "yes"):
        raise HTTPException(403, detail={"code": "control_read_only",
                                         "detail": "This installation is configured read-only."})


def audit(request: Request, action: str, target: str, outcome: str,
          detail: Mapping[str, Any] | None = None) -> bool:
    try:
        AuditLog().append(actor=_actor(request), action=action, target=target,
                          outcome=outcome, detail=detail)
        return True
    except OSError:
        # Losing the audit write must not turn a successful action into a 500,
        # but callers must not claim a receipt that was not persisted.
        return False


# ── model discovery ──────────────────────────────────────────────────────────
_GGUF_MAGIC = b"GGUF"


#: Metadata parsing reads an untrusted binary header. Every length is bounded
#: so a malformed or unreadable file is refused quickly instead of allocating.
_MAX_STRING = 1024
_MAX_KEYS = 512
_MAX_ARRAY = 64
_SCALAR_FORMATS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i",
                   6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}


def _gguf_metadata(path: Path) -> dict[str, Any]:
    """Read a few GGUF header fields honestly; returns {} when unusable."""

    def exact(handle: Any, size: int) -> bytes:
        data = handle.read(size)
        if len(data) != size:
            raise ValueError("truncated header")
        return data

    def read_string(handle: Any) -> str:
        (length,) = struct.unpack("<Q", exact(handle, 8))
        if length > _MAX_STRING:
            raise ValueError("implausible string length")
        return exact(handle, length).decode("utf-8", "replace")

    def read_value(handle: Any, kind: int, depth: int = 0) -> Any:
        if depth > 4:
            raise ValueError("metadata nesting too deep")
        if kind in _SCALAR_FORMATS:
            spec = _SCALAR_FORMATS[kind]
            return struct.unpack(spec, exact(handle, struct.calcsize(spec)))[0]
        if kind == 8:
            return read_string(handle)
        if kind == 9:
            (item_kind,) = struct.unpack("<I", exact(handle, 4))
            (count,) = struct.unpack("<Q", exact(handle, 8))
            if count > _MAX_ARRAY:
                # Skip the array rather than reading an attacker-chosen count.
                raise ValueError("implausible array length")
            return [read_value(handle, item_kind, depth + 1) for _ in range(count)]
        raise ValueError("unsupported metadata kind")

    try:
        with path.open("rb") as handle:
            if exact(handle, 4) != _GGUF_MAGIC:
                return {}
            (version,) = struct.unpack("<I", exact(handle, 4))
            if version < 1:
                return {}
            exact(handle, 8)  # tensor count is not needed here
            (kv_count,) = struct.unpack("<Q", exact(handle, 8))

            metadata: dict[str, Any] = {}
            for _ in range(min(kv_count, _MAX_KEYS)):
                try:
                    key = read_string(handle)
                    (kind,) = struct.unpack("<I", exact(handle, 4))
                    metadata[key] = read_value(handle, kind)
                except (ValueError, struct.error):
                    # Keep what was read before the first unsupported or oversized
                    # value: the fields we need appear at the head of the header.
                    break
            architecture = metadata.get("general.architecture")
            context = None
            if isinstance(architecture, str):
                context = metadata.get(f"{architecture}.context_length")
            return {
                "architecture": architecture if isinstance(architecture, str) else None,
                "context_length": int(context) if isinstance(context, (int, float)) else None,
                "gguf_version": version,
            }
    except (OSError, ValueError, struct.error):
        # An unreadable or non-GGUF file is reported as "no metadata", not guessed.
        return {}
    except Exception:  # unreachable in practice; a header parser must not 500 a list view
        return {}


def _model_roots() -> list[Path]:
    configured = (os.environ.get("NIBLIT_MODEL_DIRS") or os.environ.get("NIBLIT_GGUF_DIRS") or os.environ.get("NIBLIT_GGUF_MODEL_DIR") or "").strip()
    roots: list[Path] = []
    if configured:
        # An explicit configuration replaces the defaults; it does not add to them.
        roots.extend(Path(part).expanduser() for part in configured.split(os.pathsep) if part.strip())
    else:
        for candidate in (Path(__file__).resolve().parents[1] / "models",
                          Path.home() / "models", Path.home() / ".cache" / "niblit" / "models"):
            roots.append(candidate)
    seen: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.append(resolved)
    return seen


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _quantisation(name: str) -> str | None:
    import re

    match = re.search(r"[._-](Q\d(?:_[A-Z0-9]+)*|F16|F32|BF16|IQ\d[A-Z0-9_]*)", name, re.IGNORECASE)
    return match.group(1).upper() if match else None


def _model_id(path: Path) -> str:
    name = path.stem.lower()
    return "".join(character if character.isalnum() else "-" for character in name).strip("-")


def discover_models(*, verify_hashes: bool = False) -> dict[str, Any]:
    """Scan the configured roots for GGUF files. Reports errors; never invents."""
    state = StateStore().read()
    hashes: dict[str, str] = dict(state.get("model_hashes") or {})
    registered: list[str] = []
    refreshed: list[str] = []
    errors: list[dict[str, str]] = []
    for root in _model_roots():
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*.gguf")):
            try:
                identifier = _model_id(path)
                if identifier in hashes and identifier not in registered:
                    refreshed.append(identifier)
                if verify_hashes and identifier not in hashes:
                    hashes[identifier] = _sha256(path)
                registered.append(identifier)
            except OSError as exc:
                errors.append({"path": str(path), "error": type(exc).__name__})
    StateStore().update(model_hashes=hashes)
    return {"registered": sorted(set(registered)), "refreshed": sorted(set(refreshed)),
            "errors": errors}


def model_inventory() -> dict[str, Any]:
    """Every discovered GGUF with its real file identity and operator state."""
    state = StateStore().read()
    enabled_map: dict[str, bool] = dict(state.get("models_enabled") or {})
    hashes: dict[str, str] = dict(state.get("model_hashes") or {})
    loaded = _cloud_loaded_models()
    models: list[dict[str, Any]] = []
    missing: list[str] = []
    total_bytes = 0
    for root in _model_roots():
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*.gguf")):
            identifier = _model_id(path)
            try:
                size = path.stat().st_size
            except OSError as exc:
                missing.append(identifier)
                models.append({"model_id": identifier, "display_name": path.stem,
                               "path": str(path), "size_bytes": 0, "size_human": "0 B",
                               "sha256": hashes.get(identifier), "architecture": None,
                               "quantisation": _quantisation(path.name), "context_length": None,
                               "parameter_count": None, "enabled": False, "loaded": False,
                               "exists": False, "last_error": type(exc).__name__,
                               "last_loaded_at": None})
                continue
            total_bytes += size
            header = _gguf_metadata(path)
            models.append({
                "model_id": identifier,
                "display_name": path.stem,
                "path": str(path),
                "size_bytes": size,
                "size_human": _human(size),
                "sha256": hashes.get(identifier),
                "architecture": header.get("architecture"),
                "quantisation": _quantisation(path.name),
                "context_length": header.get("context_length"),
                "parameter_count": None,
                "enabled": bool(enabled_map.get(identifier, True)),
                "loaded": identifier in loaded,
                "exists": True,
                "last_error": None,
                "last_loaded_at": None,
                "suitability": {
                    "model_id": identifier,
                    "weights_human": _human(size),
                    "estimated_runtime_human": _human(int(size * 1.15)),
                    "available_memory_human": _available_memory_human(),
                    "context_length": header.get("context_length") or 0,
                    "verdict": "unknown",
                    "method": "file size plus 15% runtime headroom estimate; not a benchmark",
                },
            })
    roles = _roles(state, models)
    binary = runtime_binary_probe()
    # Cloud may own the runtime on another port; a loaded engine there is
    # inference. Report both facts instead of treating the local probe as truth.
    cloud_loaded = sorted(_cloud_loaded_models())
    inference_available = bool(binary["ready"] or cloud_loaded)
    return {
        "models": models,
        "roles": roles,
        "runtime": _model_runtime(),
        "inference_available": inference_available,
        "cloud_loaded_models": cloud_loaded,
        "runtime_binary": binary,
        "total_human": _human(total_bytes),
        "missing_files": missing,
        "roots": [str(root) for root in _model_roots()],
        "memory": {"total_human": _total_memory_human(),
                   "available_human": _available_memory_human()},
    }


def _cloud_loaded_models() -> set[str]:
    """Models the Cloud runtime actually has resident.

    ``/v1/models/detail`` lists the registry only; the load state lives on the
    runtime engines. Residency is authoritative, so read it first and fall back
    to the detail registry for older Cloud builds.
    """
    runtime = _json_get(_cloud_url() + "/v1/runtime", timeout=6.0)
    if isinstance(runtime, dict) and isinstance(runtime.get("engines"), dict):
        return {_model_id(Path(entry.get("model_path") or model_id))
                for model_id, entry in runtime["engines"].items()
                if isinstance(entry, dict) and entry.get("loaded")}
    payload = _json_get(_cloud_url() + "/v1/models/detail", timeout=6.0)
    if not isinstance(payload, dict):
        return set()
    loaded: set[str] = set()
    entries = payload.get("models") if isinstance(payload.get("models"), list) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("loaded") or entry.get("is_active"):
            value = entry.get("model_id") or entry.get("id") or entry.get("path")
            if isinstance(value, str):
                loaded.add(_model_id(Path(value)))
    return loaded


def _roles(state: Mapping[str, Any], models: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    assignments: dict[str, str | None] = dict(state.get("roles") or {})
    available = {model["model_id"]: model for model in models if model.get("exists")}
    canonical = {
        "reasoning": "Deliberative reasoning, proposal and critique",
        "coding": "Code generation and repair",
        "analysis": "Quantitative and market analysis narration",
        "chat": "General conversation",
        "fast": "Low-latency classification and routing",
    }
    result: dict[str, Any] = {}
    for role, description in canonical.items():
        configured = assignments.get(role)
        chosen = available.get(configured) if configured else None
        result[role] = {
            "description": description,
            "model_id": chosen["model_id"] if chosen and chosen.get("enabled") else None,
            "model_name": chosen["display_name"] if chosen and chosen.get("enabled") else None,
            "resolved": bool(chosen and chosen.get("enabled")),
            "updated_at": state.get("roles_updated_at"),
            "reason": ("assigned" if chosen and chosen.get("enabled")
                       else "assigned model is disabled or missing" if configured
                       else "no model assigned to this role"),
        }
    return result


def _model_runtime() -> dict[str, Any]:
    url = _cloud_url()
    payload = _json_get(url + "/v1/runtime/status", timeout=6.0)
    if not isinstance(payload, dict):
        return {"available": False,
                "error": f"Cloud runtime did not answer at {url}/v1/runtime/status"}
    return {"available": True, "status": payload, "owner": "niblit-cloud"}


def runtime_binary_probe() -> dict[str, Any]:
    """Report whether the managed llama.cpp server binary actually exists.

    Cloud owns the process, but Core must be able to tell the operator why a
    model that exists on disk cannot be loaded. This searches the same
    documented locations Cloud uses and never guesses from PATH.
    """
    names = ("llama-server.exe", "llama-server") if os.name == "nt" else ("llama-server",)
    searched: list[str] = []
    configured = (os.environ.get("NIBLIT_LLAMA_SERVER_BIN") or "").strip()
    if configured:
        searched.append(configured)
        if Path(configured).is_file():
            return {"ready": True, "binary": configured, "searched": searched,
                    "reason": "configured", "owner": "niblit-cloud"}
    roots = []
    runtime_dir = (os.environ.get("NIBLIT_LLAMA_RUNTIME_DIR") or "").strip()
    if runtime_dir:
        roots.append(Path(runtime_dir))
    roots.extend([Path(__file__).resolve().parents[1] / "llama-runtime",
                  Path(__file__).resolve().parents[1].parent.parent / "runtimes"])
    for root in roots:
        searched.append(str(root))
        for name in names:
            candidate = root / name
            if candidate.is_file():
                return {"ready": True, "binary": str(candidate), "searched": searched,
                        "reason": "found", "owner": "niblit-cloud"}
    return {"ready": False, "binary": None, "searched": searched,
            "reason": "llama_server_binary_missing", "owner": "niblit-cloud",
            "detail": ("No llama.cpp server binary was found at the configured or documented "
                       "locations, so no GGUF can be loaded or run. Installing language models "
                       "alone does not make inference available.")}


def _total_memory_human() -> str:
    try:
        import psutil

        return _human(int(psutil.virtual_memory().total))
    except Exception:
        return "unknown"


def _available_memory_human() -> str:
    try:
        import psutil

        return _human(int(psutil.virtual_memory().available))
    except Exception:
        return "unknown"


# ── HTTP probes ──────────────────────────────────────────────────────────────
def _lean_url() -> str:
    return ((os.environ.get(LEAN_ENV) or DEFAULT_LEAN_URL).strip()).rstrip("/")


def _cloud_url() -> str:
    return ((os.environ.get(CLOUD_ENV) or DEFAULT_CLOUD_URL).strip()).rstrip("/")


def _json_get(url: str, *, timeout: float = 3.0, headers: Mapping[str, str] | None = None) -> Any:
    import httpx

    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=1.5), trust_env=False,
                          follow_redirects=False) as client:
            response = client.get(url, headers=dict(headers or {}))
    except (httpx.HTTPError, OSError):
        return None
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except (ValueError, TypeError):
        return None


def _probe(service_id: str, url: str, path: str, *, timeout: float = 3.0) -> dict[str, Any]:
    import httpx

    started = time.perf_counter()
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=1.5), trust_env=False,
                          follow_redirects=False) as client:
            response = client.get(url + path)
        latency = (time.perf_counter() - started) * 1000
    except httpx.TimeoutException:
        return {"state": "unavailable", "detail": "readiness probe timed out",
                "latency_ms": None, "http_status": None}
    except (httpx.HTTPError, OSError) as exc:
        return {"state": "offline", "detail": f"no listener: {type(exc).__name__}",
                "latency_ms": None, "http_status": None}
    latency = round((time.perf_counter() - started) * 1000, 1)
    if response.status_code == 200:
        return {"state": "ready", "detail": f"GET {path} -> 200", "latency_ms": latency,
                "http_status": 200}
    if response.status_code in (401, 403):
        return {"state": "degraded", "detail": f"reachable but refused ({response.status_code})",
                "latency_ms": latency, "http_status": response.status_code}
    return {"state": "degraded", "detail": f"GET {path} -> {response.status_code}",
            "latency_ms": latency, "http_status": response.status_code}


# Fallback only when the runtime descriptor is unavailable. The canonical list
# of services and health routes is config/runtime.r23.json through
# modules.runtime_descriptor, so the control plane sees the whole stack.
SERVICE_DEFINITIONS = (
    ("niblit-core", "Niblit Core", "core", "SELF", "/health", None),
    ("niblit-lean-analysis", "Lean analysis service", "quantitative", "LEAN", "/healthz", None),
    ("niblit-cloud", "Niblit Cloud inference", "inference", "CLOUD", "/health", None),
)

_SERVICE_DISPLAY = {
    "core": "Niblit Core",
    "cloud": "Niblit Cloud inference",
    "lean": "Lean analysis service",
    "lean_trading_runtime": "Paper trading runtime",
    "memory_desk": "Memory desk",
    "qdrant": "Qdrant vector store",
    "freqtrade": "Freqtrade dry-run",
    "llama_cpp_8766": "llama.cpp server",
    "mt5_adapter": "MT5 adapter",
    "mobile_gateway": "Mobile gateway",
    "client_portal": "Client portal",
    "mcp_gateway": "MCP gateway",
    "mcp_gateway_gemini": "Gemini MCP gateway",
    "buffy_mcp": "Buffy MCP gateway",
    "desktop_commander": "Desktop Commander",
    "local_model_mcp": "Local Model MCP",
    "mcs": "Market Cognition System",
    "ui_dev": "Desktop UI dev server",
}
_SERVICE_ALIASES = {
    "niblit-core": "core",
    "niblit-lean-analysis": "lean",
    "niblit-cloud": "cloud",
}


def _service_catalog() -> list[dict[str, Any]]:
    """Every declared service with its health route, from the runtime descriptor."""
    try:
        from modules.runtime_descriptor import dependencies

        declared = dependencies()
    except Exception:
        declared = []
    specs: list[dict[str, Any]] = []
    for item in declared:
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        parts = urlsplit(url)
        if not name or parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        specs.append({
            "service_id": name,
            "display_name": _SERVICE_DISPLAY.get(name, name.replace("_", " ").title()),
            "kind": str(item.get("kind") or "service"),
            "origin": f"{parts.scheme}://{parts.netloc}",
            "path": parts.path or "/",
            "self": name == "core",
        })
    if specs:
        return specs
    return [
        {"service_id": service_id, "display_name": display, "kind": kind,
         "origin": "self" if source == "SELF" else (_lean_url() if source == "LEAN" else _cloud_url()),
         "path": path, "self": source == "SELF"}
        for service_id, display, kind, source, path, _ in SERVICE_DEFINITIONS
    ]


def service_status() -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor

    specs = _service_catalog()
    configured = _configured_services()

    def probe_spec(spec: dict[str, Any]) -> dict[str, Any]:
        if spec["self"]:
            return {"state": "ready", "detail": "Core is serving this request",
                    "latency_ms": 0.0, "http_status": 200}
        # Cloud can legitimately take longer than a bare loopback health check
        # while llama.cpp is busy; give it a realistic 6 s bound.
        probe_timeout = 6.0 if spec["service_id"] == "cloud" else 2.0
        return _probe(spec["service_id"], spec["origin"], spec["path"], timeout=probe_timeout)

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(specs)))) as pool:
        probes = list(pool.map(probe_spec, specs))
    services: list[dict[str, Any]] = []
    counts = {"ready": 0, "degraded": 0, "unavailable": 0, "offline": 0}
    for spec, probe in zip(specs, probes):
        service_id = spec["service_id"]
        alias = next((old for old, new in _SERVICE_ALIASES.items() if new == service_id), None)
        entry = configured.get(service_id) or (configured.get(alias) if alias else None) or {}
        state = entry.get("state_override") or probe["state"]
        counts[state] = counts.get(state, 0) + 1
        url = spec["origin"]
        services.append({
            "service_id": service_id,
            "display_name": entry.get("display_name", spec["display_name"]),
            "kind": spec["kind"],
            "host": entry.get("host") or _host_of(url),
            "port": entry.get("port") or _port_of(url),
            "health_path": spec["path"],
            "state": state,
            "detail": entry.get("detail") or probe["detail"],
            "latency_ms": probe["latency_ms"],
            "pid": entry.get("pid"),
            "managed": bool(entry.get("command")),
            "command": list(entry.get("command") or []),
            "probed_at": _iso(time.time()),
        })
    return {"services": services, "healthy": counts.get("ready", 0),
            "listening": counts.get("ready", 0) + counts.get("degraded", 0),
            "offline": counts.get("offline", 0)}


def _configured_services() -> dict[str, dict[str, Any]]:
    raw = (os.environ.get("NIBLIT_CONTROL_SERVICES") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _host_of(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return urlsplit(url).hostname or "self"
    except ValueError:
        return "self"


def _port_of(url: str) -> int | None:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        return parts.port
    except ValueError:
        return None


# ── capabilities ─────────────────────────────────────────────────────────────
CAPABILITIES = (
    ("inference.gguf", "GGUF inference", "inference",
     "POST /v1/inference/chat via Cloud llama.cpp runtime", "niblit-cloud", ["inference:run"]),
    ("quant.lean_analysis", "Lean quantitative analysis", "quantitative",
     "POST /analysis/run via niblit.lean-analysis/1", "niblit-lean-algos", ["analysis:run"]),
    ("evaluation.jobs", "Historical evaluation", "quantitative",
     "POST /market/backtest -> niblit.lean-evaluation/1", "niblit-core", ["evaluation:submit"]),
    ("market.data", "Market data providers", "market",
     "MarketDataProviders: yfinance/ccxt/oanda/alpaca", "niblit-core", ["market:read"]),
    ("execution.demo", "Demo execution", "execution",
     "CoreTradingSessions scoped demo adapters", "niblit-core", ["execution:demo"]),
    ("observability.tracing", "OpenTelemetry tracing", "observability",
     "OTLP span export with W3C propagation", "niblit-core", ["telemetry:read"]),
)


def capability_status() -> dict[str, Any]:
    state = StateStore().read()
    toggles: dict[str, bool] = dict(state.get("capabilities") or {})
    probes = {
        "inference.gguf": _probe_inference,
        "quant.lean_analysis": _probe_lean,
        "evaluation.jobs": _probe_evaluation,
        "market.data": _probe_market_data,
        "execution.demo": _probe_execution,
        "observability.tracing": _probe_tracing,
    }
    capabilities = []
    unavailable: list[str] = []
    enabled_count = 0
    for identifier, display, category, contract, provider, permissions in CAPABILITIES:
        health, detail = probes[identifier]()
        enabled = bool(toggles.get(identifier, True))
        if not enabled:
            state_name = "disabled"
        elif health == "healthy":
            state_name = "available"
        else:
            state_name = health
        if enabled:
            enabled_count += 1
        if state_name not in ("available", "disabled"):
            unavailable.append(identifier)
        capabilities.append({
            "capability_id": identifier,
            "display_name": display,
            "category": category,
            "contract": contract,
            "provider": provider,
            "permissions": permissions,
            "enabled": enabled,
            "available": state_name == "available",
            "health": state_name,
            "detail": detail,
            "state": state_name,
        })
    return {"capabilities": capabilities,
            "available": sum(1 for item in capabilities if item["available"]),
            "enabled": enabled_count,
            "unavailable": unavailable}


def _probe_inference() -> tuple[str, str]:
    payload = _json_get(_cloud_url() + "/v1/runtime/status", timeout=6.0)
    if not isinstance(payload, dict):
        return "unavailable", f"Cloud runtime did not answer at {_cloud_url()}"
    status = str(payload.get("status") or payload.get("state") or payload.get("runtime") or "ready")
    default_model = payload.get("default_model") if isinstance(payload.get("default_model"), dict) else {}
    model = payload.get("model") or payload.get("model_id") or payload.get("active_model") or default_model.get("model_id")
    if model:
        return "healthy", f"Cloud runtime {status}; model {model}"
    return "degraded", f"Cloud runtime {status}; no model reported as loaded"


def _probe_lean() -> tuple[str, str]:
    payload = _json_get(_lean_url() + "/analysis/manifest", timeout=2.0)
    if not isinstance(payload, dict):
        return "unavailable", f"Lean analysis did not answer at {_lean_url()}"
    return "healthy", f"contract {payload.get('contract_version')} with {len(payload.get('algorithms') or {})} algorithms"


def _probe_evaluation() -> tuple[str, str]:
    payload = _json_get(_lean_url() + "/evaluation/contract", timeout=2.0)
    if not isinstance(payload, dict):
        return "unavailable", f"Lean evaluation contract is not served at {_lean_url()}"
    return "healthy", f"contract {payload.get('contract_version')}"


def _probe_market_data() -> tuple[str, str]:
    # Provider availability is a module fact (the import succeeded or it did not).
    from modules import market_data_providers as providers

    flags = {name: bool(getattr(providers, name, False)) for name in
             ("_YFINANCE_OK", "_CCXT_OK", "_TWELVE_OK", "_OANDA_OK", "_ALPACA_OK")}
    available = [name.lstrip("_").removesuffix("_OK").lower()
                 for name, ready in flags.items() if ready]
    if not available:
        return "unavailable", "no market data provider library is importable"
    keyed = {name: bool(getattr(providers, key, False)) for key, name in (
        ("_OANDA_API_KEY_OK", "oanda"), ("_ALPACA_API_KEY_OK", "alpaca"))}
    configured = ", ".join(f"{name} key={'set' if ready else 'unset'}"
                           for name, ready in keyed.items())
    detail = "importable providers: " + ", ".join(available)
    if configured:
        detail += f" ({configured})"
    return "healthy", detail


def _probe_execution() -> tuple[str, str]:
    from modules.trading_session_api import demo_control_policy

    try:
        policy = demo_control_policy({"sessions": [], "orders": []})
    except Exception as exc:  # the control runtime is not importable in this process
        return "unavailable", f"trading control unavailable: {type(exc).__name__}"
    if policy.get("delivery_authorized"):
        return "healthy", "demo delivery transport verified"
    return "degraded", str(policy.get("delivery_blocker") or "no verified demo delivery transport")


def _probe_tracing() -> tuple[str, str]:
    from modules import telemetry

    status = telemetry.telemetry_status()
    if status["state"] == "ready":
        return "healthy", f"exporting to {status['endpoint']}"
    return "degraded", f"telemetry {status['state']}: {status['detail']}"


# ── architecture ─────────────────────────────────────────────────────────────
ARCHITECTURE_LAYERS = {
    "1-runtime": "Process, boot and lifecycle",
    "2-cognitive": "Reasoning, memory and model orchestration",
    "3-quantitative": "Deterministic computation and evaluation",
    "4-trading": "Market state, risk, governance and execution",
    "5-interface": "HTTP surfaces and desktop contracts",
    "6-operations": "Telemetry, audit and delivery",
}

ARCHITECTURE_CATALOGUE = (
    ("runtime.bootstrap", 1, "module_loader", "infrastructure", "modules/runtime_bootstrap.py"),
    ("runtime.lifecycle", 1, "lifecycle_engine", "manager", "modules/runtime_lifecycle.py"),
    ("cognitive.brain", 2, "niblit_brain", "reasoning", "niblit_brain.py"),
    ("cognitive.router", 2, "brain_router", "routing", "modules/brain_router.py"),
    ("cognitive.reasoning_producer", 2, "market_reasoning_producer", "producer", "modules/market_reasoning_producer.py"),
    ("quant.lean_client", 3, "lean_analysis_client", "client", "modules/lean_analysis_client.py"),
    ("quant.registry", 3, "algorithm_registry", "registry", "niblit_lean_algos/analysis/registry.py"),
    ("quant.evaluation", 3, "evaluation_jobs", "orchestrator", "modules/evaluation_jobs.py"),
    ("trading.strategy", 4, "strategy_manager", "assessment", "modules/strategy_manager.py"),
    ("trading.sessions", 4, "core_trading_sessions", "session", "modules/core_trading_sessions.py"),
    ("trading.risk", 4, "portfolio_risk", "calculation", "modules/portfolio_risk.py"),
    ("trading.policy", 4, "policy_lifecycle", "governance", "modules/policy_lifecycle.py"),
    ("trading.market_api", 4, "market_api", "api", "modules/market_api.py"),
    ("interface.core_server", 5, "server", "api", "server.py"),
    ("interface.control_api", 5, "control_api", "api", "modules/control_api.py"),
    ("interface.desktop_models", 5, "controlPlaneApi", "contract", "../niblit-ui/src/services/controlPlaneApi.ts"),
    ("ops.telemetry", 6, "telemetry", "instrumentation", "modules/telemetry.py"),
    ("ops.audit", 6, "control_api", "record", "modules/control_api.py"),
)


def architecture_payload() -> dict[str, Any]:
    state = StateStore().read()
    root = Path(__file__).resolve().parents[1]
    catalogue = []
    for node_id, layer, module, capability_class, relative in ARCHITECTURE_CATALOGUE:
        candidate = (root / relative).resolve()
        catalogue.append({
            "node_id": node_id,
            "layer": layer,
            "module": module,
            "capability_class": capability_class,
            "path": relative,
            "present": candidate.exists(),
        })
    return {"layers": ARCHITECTURE_LAYERS, "catalogue": catalogue,
            "last_verification": state.get("architecture") or {"verified": False}}


def verify_architecture() -> dict[str, Any]:
    payload = architecture_payload()
    nodes = []
    counts = {"implemented": 0, "missing": 0}
    per_layer: dict[str, dict[str, int]] = {name.split("-")[0]: {"implemented": 0, "missing": 0}
                                            for name in ARCHITECTURE_LAYERS}
    for entry in payload["catalogue"]:
        status = "implemented" if entry["present"] else "missing"
        counts[status] += 1
        bucket = per_layer.setdefault(str(entry["layer"]), {"implemented": 0, "missing": 0})
        bucket[status] = bucket.get(status, 0) + 1
        nodes.append({**entry, "status": status, "checks": 1, "resolved": 1 if entry["present"] else 0})
    summary = {
        "verified": True,
        "verified_at": _iso(time.time()),
        "counts": counts,
        "per_layer": per_layer,
        "nodes": nodes,
        "method": "source presence check against the declared architecture catalogue; "
                  "presence is not runtime health",
    }
    StateStore().update(architecture=summary)
    return {"counts": counts, "total": sum(counts.values()),
            "verified_at": summary["verified_at"]}


# ── service operations ───────────────────────────────────────────────────────
def _log_path(service_id: str) -> Path:
    return data_dir() / "control_logs" / f"{service_id}.log"


def start_service(service_id: str) -> dict[str, Any]:
    configured = _configured_services().get(service_id) or {}
    command = list(configured.get("command") or [])
    if not command:
        raise HTTPException(409, detail={
            "code": "unmanaged_service",
            "detail": f"{service_id} has no launch command; Core will not start a process it cannot describe",
            "owner": "operator",
        })
    log_path = _log_path(service_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("a", encoding="utf-8")
    try:
        process = subprocess.Popen(  # noqa: S603 - explicit operator-supplied command
            command, cwd=configured.get("cwd") or None,
            stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, ValueError) as exc:
        handle.close()
        raise HTTPException(503, detail={"code": "spawn_failed",
                                         "detail": f"{type(exc).__name__}: {exc}"}) from exc
    configured["pid"] = process.pid
    configured["started_at"] = _iso(time.time())
    services = _configured_services()
    services[service_id] = configured
    StateStore().update(services=services)
    return {"started": True, "pid": process.pid, "service_id": service_id,
            "log_path": str(log_path), "detail": "process spawned; readiness not yet proven"}


def stop_service(service_id: str) -> dict[str, Any]:
    configured = _configured_services().get(service_id) or {}
    pid = configured.get("pid")
    if not pid:
        raise HTTPException(409, detail={"code": "not_managed",
                                         "detail": f"{service_id} has no pid recorded by this control plane"})
    try:
        import psutil

        process = psutil.Process(int(pid))
        process.terminate()
        process.wait(timeout=10)
    except ImportError:
        import signal

        os.kill(int(pid), signal.SIGTERM)
    except Exception as exc:
        raise HTTPException(409, detail={"code": "stop_failed",
                                         "detail": f"{type(exc).__name__}: {exc}"}) from exc
    configured.pop("pid", None)
    services = _configured_services()
    services[service_id] = configured
    StateStore().update(services=services)
    return {"stopped": True, "service_id": service_id, "pid": pid}


def service_logs(service_id: str, lines: int = 200) -> dict[str, Any]:
    path = _log_path(service_id)
    if not path.exists():
        return {"lines": [], "log_path": str(path), "exists": False}
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": content[-max(1, min(lines, 2000)):], "log_path": str(path), "exists": True}


def listeners() -> list[dict[str, Any]]:
    try:
        import psutil
    except ImportError:
        return []
    found: list[dict[str, Any]] = []
    for connection in psutil.net_connections(kind="inet"):
        if connection.status != psutil.CONN_LISTEN or not connection.laddr:
            continue
        found.append({"host": connection.laddr.ip, "port": connection.laddr.port,
                      "pid": connection.pid})
    return found


# ── routes ───────────────────────────────────────────────────────────────────
class DiscoverBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verify_hashes: bool = False


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str | None = Field(default=None, max_length=200)


class ToggleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    guard(request)
    inventory = model_inventory()
    models = inventory["models"]
    return {
        "contract": CONTRACT,
        "models": {
            "model_count": len(models),
            "enabled": sum(1 for model in models if model["enabled"]),
            "loaded": [model["model_id"] for model in models if model["loaded"]],
            "total_human": inventory["total_human"],
            "missing_files": inventory["missing_files"],
            "roots": inventory["roots"],
            "memory": inventory["memory"],
        },
        "services": service_status(),
        "capabilities": capability_status(),
        "audit": AuditLog().entries(25),
        "providers": _provider_summary(),
    }


@router.get("/models")
def models(request: Request) -> dict[str, Any]:
    guard(request)
    return model_inventory()


@router.get("/providers")
def provider_status(request: Request) -> dict[str, Any]:
    """LLM provider availability as the running Core observes it."""
    guard(request)
    return _provider_status()


@router.post("/models/discover")
def models_discover(body: DiscoverBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    result = discover_models(verify_hashes=body.verify_hashes)
    audit(request, "models.discover", "gguf", "ok", {"registered": len(result["registered"]),
                                                     "errors": len(result["errors"])})
    return result


_MODEL_ACTIONS = {"enable", "disable", "load", "unload", "verify"}


@router.post("/models/{model_id}/{action}")
def model_action(model_id: str, action: str, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    if action not in _MODEL_ACTIONS:
        raise HTTPException(404, detail={"code": "unknown_action", "action": action})
    state = StateStore().read()
    enabled = dict(state.get("models_enabled") or {})
    if action in ("enable", "disable"):
        known = {model["model_id"] for model in model_inventory()["models"]}
        if model_id not in known:
            raise HTTPException(404, detail={"code": "unknown_model", "model_id": model_id})
        enabled[model_id] = action == "enable"
        StateStore().update(models_enabled=enabled)
        audit(request, f"models.{action}", model_id, "ok")
        return {"model_id": model_id, "enabled": enabled[model_id], "state": "registered"}
    if action == "verify":
        target = next((model for model in model_inventory()["models"]
                       if model["model_id"] == model_id), None)
        if target is None:
            raise HTTPException(404, detail={"code": "unknown_model", "model_id": model_id})
        if not target["exists"]:
            raise HTTPException(409, detail={"code": "file_missing", "path": target["path"]})
        digest = _sha256(Path(target["path"]))
        hashes = dict(state.get("model_hashes") or {})
        hashes[model_id] = digest
        StateStore().update(model_hashes=hashes)
        audit(request, "models.verify", model_id, "ok", {"sha256": digest})
        return {"model_id": model_id, "sha256": digest, "verified": True}
    # load / unload belong to the process owner.
    raise HTTPException(409, detail={
        "code": "model_lifecycle_owned_by_cloud",
        "detail": "The llama.cpp process is owned by niblit-cloud; Core observes it and will not "
                  "start a second runtime that would contend for the same model file.",
        "owner": "niblit-cloud",
        "observed_runtime": _model_runtime(),
    })


@router.put("/roles/{role}")
def assign_role(role: str, body: RoleBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    known = {model["model_id"]: model for model in model_inventory()["models"]}
    if body.model_id is not None:
        model = known.get(body.model_id)
        if model is None:
            raise HTTPException(404, detail={"code": "unknown_model", "model_id": body.model_id})
        if not model["exists"]:
            raise HTTPException(409, detail={"code": "file_missing", "path": model["path"]})
        if not model["enabled"]:
            raise HTTPException(409, detail={"code": "model_disabled", "model_id": body.model_id})
    state = StateStore().read()
    roles = dict(state.get("roles") or {})
    if body.model_id is None:
        roles.pop(role, None)
    else:
        roles[role] = body.model_id
    updated = StateStore().update(roles=roles, roles_updated_at=_iso(time.time()))
    audit(request, "roles.assign", role, "ok", {"model_id": body.model_id})
    return _roles(updated, model_inventory()["models"])[role]


@router.get("/route/{role}")
def route_role(role: str, request: Request) -> dict[str, Any]:
    guard(request)
    inventory = model_inventory()
    entry = _roles(StateStore().read(), inventory["models"]).get(role)
    if entry is None:
        raise HTTPException(404, detail={"code": "unknown_role", "role": role})
    return {"role": role, "model_id": entry["model_id"], "model_name": entry["model_name"],
            "reason": entry["reason"]}


@router.get("/services")
def services(request: Request) -> dict[str, Any]:
    guard(request)
    return service_status()


@router.post("/services/{service_id}/{action}")
def service_action(service_id: str, action: str, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    canonical_id = _SERVICE_ALIASES.get(service_id, service_id)
    if canonical_id not in {spec["service_id"] for spec in _service_catalog()}:
        raise HTTPException(404, detail={"code": "unknown_service", "service_id": service_id})
    if action == "probe":
        result = next(entry for entry in service_status()["services"]
                      if entry["service_id"] == canonical_id)
        audit(request, "services.probe", service_id, result["state"], {"detail": result["detail"]})
        return result
    if action == "start":
        result = start_service(service_id)
        audit(request, "services.start", service_id, "ok", result)
        return result
    if action == "stop":
        result = stop_service(service_id)
        audit(request, "services.stop", service_id, "ok", result)
        return result
    raise HTTPException(404, detail={"code": "unknown_action", "action": action})


@router.get("/services/{service_id}/logs")
def service_log(service_id: str, request: Request, lines: int = 200) -> dict[str, Any]:
    guard(request)
    return service_logs(service_id, lines)


@router.get("/capabilities")
def capabilities(request: Request) -> dict[str, Any]:
    guard(request)
    return capability_status()


@router.post("/capabilities/{capability_id}/toggle")
def toggle_capability(capability_id: str, body: ToggleBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    if capability_id not in {entry[0] for entry in CAPABILITIES}:
        raise HTTPException(404, detail={"code": "unknown_capability", "capability_id": capability_id})
    state = StateStore().read()
    toggles = dict(state.get("capabilities") or {})
    toggles[capability_id] = body.enabled
    StateStore().update(capabilities=toggles)
    audit(request, "capabilities.toggle", capability_id, "ok", {"enabled": body.enabled})
    return next(item for item in capability_status()["capabilities"]
                if item["capability_id"] == capability_id)


@router.get("/audit")
def audit_entries(request: Request, limit: int = 100) -> dict[str, Any]:
    guard(request)
    return {"entries": AuditLog().entries(limit)}


@router.get("/listeners")
def listener_list(request: Request) -> dict[str, Any]:
    guard(request)
    return {"listeners": listeners()}


@router.get("/architecture")
def architecture(request: Request) -> dict[str, Any]:
    guard(request)
    return architecture_payload()


@router.post("/architecture/verify")
def architecture_verify(request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    result = verify_architecture()
    audit(request, "architecture.verify", "catalogue", "ok", result["counts"])
    return result


@router.get("/doctor")
def runtime_doctor_report(request: Request) -> dict[str, Any]:
    """Return the authoritative supervisor dependency and process-identity report."""
    guard(request)
    from modules.runtime_doctor import supervisor_doctor
    try:
        return supervisor_doctor()
    except Exception as exc:
        raise HTTPException(status_code=503, detail={
            "code": "runtime_doctor_unavailable",
            "detail": f"{type(exc).__name__}: {exc}",
        }) from exc


@router.get("/runtime")
def runtime(request: Request) -> dict[str, Any]:
    """Composite runtime view: what is serving, what it is doing, and how it knows."""
    guard(request)
    from modules import telemetry

    services_payload = service_status()
    inventory = model_inventory()
    return {
        "contract": CONTRACT,
        "runtime_id": os.environ.get("NIBLIT_RUNTIME_ID") or "niblit-desktop-runtime",
        "status": "running" if services_payload["healthy"] >= 2 else "degraded",
        "services": [
            {"service_id": service["service_id"], "state": service["state"],
             "health": "healthy" if service["state"] == "ready" else service["state"],
             "latency_ms": service["latency_ms"], "detail": service["detail"]}
            for service in services_payload["services"]
        ],
        "inference": {
            "owner": "niblit-cloud",
            "runtime": inventory["runtime"],
            "loaded": [model["model_id"] for model in inventory["models"] if model["loaded"]],
        },
        "evaluation_jobs": _evaluation_summary(),
        "telemetry": telemetry.telemetry_status(),
        "timestamp": _iso(time.time()),
    }


# ── router inventory ─────────────────────────────────────────────────────────
# The Desktop boot screen asks Core which control-plane routers are actually
# mounted. That is a real question — "did this build wire the surface it
# claims?" — so the answer is derived from the live application object, using
# FastAPI's documented ``request.app`` and Starlette's ``app.routes``, and never
# from a hardcoded success list. A router that is not included is reported as
# ``missing``, which is exactly what makes the boot warning meaningful.

#: Declared control-plane surfaces and the path prefix each one owns.
CONTROL_PLANE_ROUTERS: dict[str, str] = {
    "control": "/control",
    "market": "/market",
    "venues": "/api/venues",
    "capabilities": "/api/capabilities",
    "commands": "/api/commands",
    "desktop": "/api/desktop",
    "boot": "/api/boot",
}


def _surface_paths(app: Any) -> tuple[list[str], str]:
    """Every path this application advertises, and how it was obtained.

    Core composes operator surfaces as sub-applications, so ``app.routes``
    only holds the base routes while the composed surface is published in the
    application's own OpenAPI schema (``app.openapi()``, the documented FastAPI
    enumeration). The schema is preferred and ``app.routes`` is the fallback,
    so an application whose schema cannot be generated still answers honestly
    instead of reporting every router missing.
    """
    try:
        schema = app.openapi()
        if isinstance(schema, dict):
            advertised = [p for p in schema.get("paths", {}) if isinstance(p, str) and p.startswith("/")]
            if advertised:
                return advertised, "openapi"
    except Exception:
        pass
    collected: list[str] = []
    for route in getattr(app, "routes", []) or []:
        path = getattr(route, "path", "")
        if isinstance(path, str) and path.startswith("/"):
            collected.append(path)
    return collected, "routes"


def router_inventory(app: Any) -> dict[str, Any]:
    """Report each declared control-plane router as mounted or missing.

    Values are plain strings ("mounted"/"missing") because that is the shape
    the Desktop boot contract consumes; per-router route counts travel in a
    separate ``detail`` map so the contract stays stable and the evidence stays
    available.
    """
    paths, source = _surface_paths(app)

    routers: dict[str, str] = {}
    detail: dict[str, dict[str, Any]] = {}
    for name, prefix in CONTROL_PLANE_ROUTERS.items():
        matched = [p for p in paths if p == prefix or p.startswith(prefix + "/")]
        routers[name] = "mounted" if matched else "missing"
        detail[name] = {"prefix": prefix, "routes": len(matched)}
    return {
        "contract": CONTRACT,
        "routers": routers,
        "detail": detail,
        "route_total": len(paths),
        "source": source,
        "checked_at": _iso(time.time()),
    }


#: The Desktop boot screen calls this exact path, so it is published verbatim
#: instead of forcing the client to know the /control prefix.
control_plane_router = APIRouter(prefix="/api/control-plane", tags=["control-plane"])


@control_plane_router.get("/routers")
def control_plane_routers(request: Request):
    guard(request)
    return router_inventory(request.app)


@router.get("/routers")
def control_routers(request: Request):
    """Same inventory on Core's own control surface."""
    guard(request)
    return router_inventory(request.app)


def _evaluation_summary() -> dict[str, Any]:
    from modules.evaluation_jobs import EvaluationJobStore, default_store_path

    path = default_store_path()
    if not Path(path).exists():
        return {"available": False, "reason": "no evaluation job store yet", "jobs": []}
    try:
        jobs = EvaluationJobStore(path).list(10)
    except Exception as exc:
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}", "jobs": []}
    return {"available": True, "jobs": jobs}


__all__ = ["CONTRACT", "CONTROL_PLANE_ROUTERS", "AuditLog", "StateStore", "audit",
           "control_plane_router", "discover_models", "guard", "model_inventory",
           "router", "router_inventory", "service_status", "verify_architecture"]


# ── governed MCP administration projections ──────────────────────────────────
# These routes are operator-facing projections over Core-owned policy. They do
# not start/reload MCP processes or mint/consume desktop approval IDs.
@router.get("/mcp/profiles")
def mcp_client_profiles(request: Request) -> dict[str, Any]:
    guard(request)
    from modules.mcp_profile_policy import load_profiles

    profiles = load_profiles()
    safe = []
    for profile_id, profile in sorted(profiles.items()):
        safe.append({
            "profile_id": profile_id,
            "enabled": profile["enabled"],
            "display_name": profile["display_name"],
            "client_family": profile["client_family"],
            "expected_principal_ids": profile.get("expected_principal_ids", []),
            "default_workspace": profile.get("default_workspace"),
            "allowed_root_ids": profile.get("allowed_root_ids", []),
            "transports": profile.get("transports", []),
            "include_desktop_tools": profile.get("include_desktop_tools", False),
            "expected_tool_count": profile["expected_tool_count"],
            "notes": profile.get("notes", ""),
        })
    return {
        "contract": "niblit.mcp-client-profiles/1",
        "profiles": safe,
        "catalogue": {
            "state": "source_registered_contract_not_live_session",
            "resources": [
                "niblit://governance/client-profiles",
                "niblit://governance/workspace-policy",
                "niblit://governance/memory-ownership",
            ],
            "prompts": [
                "governed_multi_agent_handoff",
                "bountyforge_evidence_to_package",
            ],
        },
    }


@router.get("/mcp/status")
def mcp_gateway_status(request: Request) -> dict[str, Any]:
    guard(request)
    import httpx

    gateway_url = "http://127.0.0.1:8794"
    health: dict[str, Any] | None = None
    gateway_projection: dict[str, Any] | None = None
    http_status: int | None = None
    status_http: int | None = None
    try:
        with httpx.Client(timeout=httpx.Timeout(3.0, connect=1.0),
                          trust_env=False, follow_redirects=False) as client:
            response = client.get(gateway_url + "/healthz")
            status_response = client.get(gateway_url + "/internal/status")
        http_status = response.status_code
        status_http = status_response.status_code
        parsed = response.json()
        status_parsed = status_response.json()
        if isinstance(parsed, dict):
            health = {
                "status": parsed.get("status"),
                "contract": parsed.get("contract"),
                "server_id": parsed.get("server_id"),
                "version": parsed.get("version"),
                "identity_configured": parsed.get("identity_configured"),
                "core": parsed.get("core"),
                "oauth_enabled": (parsed.get("oauth") or {}).get("enabled")
                    if isinstance(parsed.get("oauth"), dict) else None,
            }
        if isinstance(status_parsed, dict):
            gateway_projection = status_parsed
    except (httpx.HTTPError, OSError, ValueError):
        health = None
        gateway_projection = None
    profile_id = (gateway_projection or {}).get("client_profile_id")
    configured_count = (gateway_projection or {}).get("configured_tool_count")
    declared = _declared_mcp_endpoints()
    return {
        "gateway_url": gateway_url + "/mcp",
        "endpoint_posture": _endpoint_posture(declared, gateway_url, http_status),
        "loopback_gateway_url": gateway_url + "/mcp",
        "healthz_http_status": http_status,
        "gateway_status_http_status": status_http,
        "live_health": health,
        "gateway_state": ("healthy" if http_status == 200 and status_http == 200
                          and gateway_projection and gateway_projection.get("status") == "ok"
                          else "degraded" if http_status is not None
                          else "offline"),
        "configured_process_profile": profile_id,
        "configured_tool_count": configured_count,
        "configured_resources": (gateway_projection or {}).get("resources", []),
        "configured_prompts": (gateway_projection or {}).get("prompts", []),
        "live_tool_count": None,
        "live_tool_count_state": "not_verified_without_authenticated_tools_list",
        "connected_sessions": {
            "state": "not_observable",
            "detail": "The HTTP gateway is stateless and does not maintain an operator-visible connected-client session registry.",
        },
        "desktop_approval_binding": {
            "authority": "core.modules.approval_authority",
            "tool_binding": True,
            "principal_binding": True,
            "ttl_binding": True,
            "single_use": True,
            "canonical_workspace_root_binding": True,
            "target_path_binding": True,
            "content_digest_binding": True,
            "argv_digest_binding": True,
            "queue_enumeration": True,
            "queue_endpoint": "/control/mcp/desktop-approvals",
            "approval_ids_exposed_in_queue": False,
            "status": "core_sha256_principal_tool_workspace_action_single_use_ttl",
        },
    }


@router.get("/mcp/principals")
def mcp_principal_profiles(request: Request) -> dict[str, Any]:
    guard(request)
    path = Path(__file__).resolve().parents[1] / "config" / "external_principals.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(503, detail={"code": "principal_policy_unavailable"}) from exc
    principals = []
    for principal_id, principal in sorted((document.get("principals") or {}).items()):
        principals.append({
            "principal_id": principal_id,
            "role": principal.get("role"),
            "client_id": principal.get("client_id"),
            "enabled": bool(principal.get("enabled")),
            "scopes": list(principal.get("scopes") or []),
            "workspaces": list(principal.get("workspaces") or []),
        })
    return {"principals": principals}


@router.get("/mcp/desktop-approvals")
def mcp_desktop_approval_queue(request: Request, limit: int = 100) -> dict[str, Any]:
    """List Core-issued pending approval metadata without re-exposing bearer ids."""
    guard(request)
    from modules.approval_authority import pending_approvals

    try:
        items = pending_approvals(max(1, min(int(limit), 100)))
    except Exception as exc:
        raise HTTPException(503, detail={"code": "approval_authority_unavailable"}) from exc
    return {
        "contract": "niblit.core-approvals/1",
        "items": items,
        "count": len(items),
        "approval_ids_exposed": False,
        "authority": "core.modules.approval_authority",
        "binding": "principal_tool_workspace_action_sha256_ttl_single_use",
    }


@router.get("/mcp/task-approvals")
def mcp_task_approval_queue(request: Request, limit: int = 100) -> dict[str, Any]:
    guard(request)
    from modules.agent_task_engine import get_task_engine

    engine = get_task_engine()
    bounded = max(1, min(int(limit), 100))
    with engine.gateway.db() as db:
        rows = db.execute(
            "SELECT t.id AS task_id, t.state AS task_state, s.idx AS step_index, "
            "s.capability AS capability, s.status AS step_status "
            "FROM agent_tasks t JOIN agent_task_steps s ON s.task_id=t.id "
            "WHERE s.status='awaiting_approval' "
            "ORDER BY t.created ASC, s.idx ASC LIMIT ?",
            (bounded,),
        ).fetchall()
    return {
        "items": [{
            "task_id": row["task_id"],
            "task_state": row["task_state"],
            "step_index": row["step_index"],
            "capability": row["capability"],
            "step_status": row["step_status"],
            "approval_id": None,
            "approval_binding": "core_sha256_principal_task_action_step_capability_tool_workspace_arguments_single_use",
        } for row in rows],
        "count": len(rows),
        "desktop_approval_queue": {
            "available": True,
            "endpoint": "/control/mcp/desktop-approvals",
            "approval_ids_exposed": False,
            "reason": "Core-issued approval metadata is enumerable; bearer IDs are returned only once at operator issuance.",
        },
    }


@router.get("/workspace-selection")
def workspace_selection_read(request: Request) -> dict[str, Any]:
    guard(request)
    from modules.workspace_selection import DEFAULT_SETTINGS_PATH, load_workspace_settings

    settings = load_workspace_settings()
    raw = (DEFAULT_SETTINGS_PATH.read_bytes()
           if DEFAULT_SETTINGS_PATH.exists()
           else json.dumps(settings, sort_keys=True).encode("utf-8"))
    return {"settings": settings, "sha256": hashlib.sha256(raw).hexdigest()}


@router.put("/workspace-selection")
def workspace_selection_update(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    if set(payload) != {"settings", "confirm", "expected_sha256"}:
        raise HTTPException(422, detail={"code": "workspace_update_fields_invalid"})
    from modules.workspace_selection import (
        DEFAULT_SETTINGS_PATH, WorkspaceSelectionError, load_workspace_settings,
        save_workspace_settings, validate_settings,
    )

    if payload.get("confirm") is not True:
        raise HTTPException(400, detail={"code": "operator_confirmation_required"})
    supplied_digest = str(payload.get("expected_sha256") or "")
    if not supplied_digest:
        raise HTTPException(428, detail={"code": "if_match_digest_required"})
    current = load_workspace_settings()
    current_raw = (DEFAULT_SETTINGS_PATH.read_bytes()
                   if DEFAULT_SETTINGS_PATH.exists()
                   else json.dumps(current, sort_keys=True).encode("utf-8"))
    current_digest = hashlib.sha256(current_raw).hexdigest()
    if not secrets.compare_digest(supplied_digest, current_digest):
        raise HTTPException(409, detail={"code": "workspace_settings_changed",
                                         "current_sha256": current_digest})
    try:
        settings = validate_settings(payload.get("settings") or {})
        saved = save_workspace_settings(settings)
    except WorkspaceSelectionError as exc:
        raise HTTPException(422, detail={"code": str(exc)}) from exc
    raw = DEFAULT_SETTINGS_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    audit_recorded = audit(
        request, "workspace.selection.update", "designated-workspace", "ok",
        {"default_workspace": saved["default_workspace"],
         "active_root_id": saved["active_root_id"],
         "pinned_root_ids": saved["pinned_root_ids"],
         "settings_sha256": digest},
    )
    return {"settings": saved, "sha256": digest, "audit_recorded": audit_recorded}


@router.get("/mcp/audit")
def mcp_redacted_audit(request: Request, limit: int = 100) -> dict[str, Any]:
    guard(request)
    from modules.external_capability_facade import get_facade

    facade = get_facade()
    return {"items": facade.recent_audit(max(1, min(int(limit), 200)))}
