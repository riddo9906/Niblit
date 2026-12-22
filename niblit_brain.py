#!/usr/bin/env python3
"""NIBLIT BRAIN MODULE - Enhanced Edition

Handles thinking, learning, HFBrain integration, self modules, and router compatibility.

IMPORTANT: This module handles GENERAL CHAT ONLY.
Commands are handled by niblit_core.py via CommandRegistry.
Do NOT process commands here.

Enhancements:
1. Circuit breakers for fault tolerance
2. Telemetry and metrics tracking
3. Rate limiting on brain operations
4. Multi-level caching for thinking
5. Batch processing for learning
6. Event sourcing for audit trail
7. Structured logging with correlation IDs
8. Multi-Agent Internal Debate Layer (Phase 14)
"""

__all__ = [
    "BrainTrainer", "NiblitCloudBrain",
    "get_niblit_cloud_brain", "set_cloud_brain_url", "hf_query",
    "get_brain_debate_status", "_update_brain_debate_trust",
    "BRAIN_DEBATE_ENABLED", "BRAIN_DEBATE_TRUST_LR",
]

import re
import sys
import os
import contextlib
import datetime
import logging
import asyncio
import threading
from collections.abc import AsyncIterator
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

log = logging.getLogger("NiblitBrain")

# ── KB text safety ────────────────────────────────────────────────────────────
_KB_TEXT_MAX_CHARS = int(os.environ.get("NIBLIT_KB_TEXT_MAX_CHARS", "1500"))
_CONTEXT_MAX_CHARS = int(os.environ.get("NIBLIT_BRAIN_CONTEXT_MAX_CHARS", "6000"))
_CHAT_HISTORY_MSG_LIMIT: int = int(os.environ.get("NIBLIT_BRAIN_CHAT_HISTORY_LIMIT", "20"))
_CHAT_HISTORY_CONTENT_CHARS: int = int(os.environ.get("NIBLIT_BRAIN_CHAT_HISTORY_CONTENT_CHARS", "800"))
_DEFAULT_CLOUD_MAX_TOKENS: int = int(os.environ.get("NIBLIT_CLOUD_MAX_TOKENS", os.environ.get("NIBLIT_LOCAL_MAX_NEW", "512")))

_CONTROL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]"
)

# ── Casual-input detection ────────────────────────────────────────────────────

_NON_CASUAL_KEYWORDS = frozenset({
    "run", "fix", "recall", "learn", "search", "code", "status",
    "help", "teach", "research", "define", "explain", "calculate",
    "what", "why", "when", "where", "which",
    "generate", "write", "build", "create", "find", "show",
    "autonomous", "brain", "memory", "toggle", "knowledge",
})

_HOW_QUERY_RE = re.compile(r"\bhow\s+(do|does|to|can|could|should|would|is)\b")

def _is_casual_input(text: str) -> bool:
    """Return True when *text* looks like a casual greeting or short chat opener.

    A message is casual when:
    - It contains ≤ 6 words, AND
    - It contains no question mark (?), AND
    - None of its words are command / question keywords.

    Casual messages skip the full KB/RAG/SECA pipeline in think() and are
    answered directly by the local brain's lightweight chat prompt — avoiding
    ~900-token system-prompt overhead for simple greetings.
    """
    stripped = text.strip()
    if "?" in stripped:
        return False
    lowered = stripped.lower()
    words = lowered.split()
    if len(words) > 6:
        return False
    if _HOW_QUERY_RE.search(lowered):
        return False
    if any(w in _NON_CASUAL_KEYWORDS for w in words):
        return False
    return True

# ── Phase 14: Multi-Agent Internal Debate Layer ───────────────────────────────

BRAIN_DEBATE_ENABLED: bool = (
    os.environ.get("BRAIN_DEBATE_ENABLED", "1").lower() not in ("0", "false", "no")
)
BRAIN_DEBATE_TRUST_LR: float = float(os.environ.get("BRAIN_DEBATE_TRUST_LR", "0.05"))

_BRAIN_DEBATE_TRUST: Dict[str, float] = {
    "conservative": 0.5,
    "balanced": 0.5,
    "creative": 0.5,
}
_brain_debate_last_winner: str = ""
_brain_debate_lock = threading.Lock()

def _build_brain_debate_proposals(
    user_input: str,
    llm_enabled: bool,
) -> Dict[str, Dict[str, Any]]:
    """Build one routing-strategy proposal per internal debate agent.

    Each proposal is a dict of hint flags passed to :meth:`NiblitBrain.think`:

    conservative — prefer offline path (local brain / KB only); no cloud calls
    balanced     — use the default routing logic unchanged
    creative     — prefer cloud + RAG augmentation; richer context

    Returns ``{"conservative": {...}, "balanced": {...}, "creative": {...}}``.
    """
    base: Dict[str, Any] = {"llm_enabled": llm_enabled, "user_input": user_input}
    return {
        "conservative": {
            **base,
            "prefer_local": True,
            "use_rag": False,
            "rationale": f"DEBATE/conservative({user_input[:30]})",
        },
        "balanced": {
            **base,
            "prefer_local": False,
            "use_rag": True,
            "rationale": f"DEBATE/balanced({user_input[:30]})",
        },
        "creative": {
            **base,
            "prefer_local": False,
            "use_rag": True,
            "augment_context": True,
            "rationale": f"DEBATE/creative({user_input[:30]})",
        },
    }

def _brain_debate_vote(
    proposals: Dict[str, Dict[str, Any]],
    agent_trust: Dict[str, float],
) -> tuple:
    """Select the winning proposal by highest agent trust.

    ``balanced`` is the tiebreaker when scores are equal.
    Returns ``(winner_name, winning_proposal)``.
    """
    if not proposals:
        return ("balanced", {"rationale": "DEBATE: no proposals"})

    best_agent = max(
        proposals.keys(),
        key=lambda a: (agent_trust.get(a, 0.5), a == "balanced"),
    )
    winner = proposals[best_agent]

    votes_summary = " | ".join(
        f"{a}={agent_trust.get(a, 0.5):.3f}" for a in sorted(proposals.keys())
    )
    winner["rationale"] = (
        f"DEBATE_WIN/{best_agent}[{votes_summary}]→{winner.get('rationale', '')}"
    )
    return (best_agent, winner)

def _update_brain_debate_trust(winner: str, outcome: float) -> None:
    """Update *winner*'s trust score using a TD-style rule.

    ``outcome`` should be in ``[0, 1]``; 1.0 = excellent response,
    0.0 = poor or failed response.  Values near 0.5 leave trust unchanged.

    ``new_trust = clamp(old_trust + BRAIN_DEBATE_TRUST_LR × (outcome − 0.5))``
    """
    global _brain_debate_last_winner  # pylint: disable=global-statement
    with _brain_debate_lock:
        old = _BRAIN_DEBATE_TRUST.get(winner, 0.5)
        new = max(0.05, min(0.95, old + BRAIN_DEBATE_TRUST_LR * (outcome - 0.5)))
        _BRAIN_DEBATE_TRUST[winner] = round(new, 4)
        _brain_debate_last_winner = ""  # consumed

def get_brain_debate_status() -> Dict[str, Any]:
    """Return a dict summarising the current debate-layer state."""
    return {
        "debate_enabled": BRAIN_DEBATE_ENABLED,
        "brain_debate_trust_lr": BRAIN_DEBATE_TRUST_LR,
        "debate_agent_trust": dict(_BRAIN_DEBATE_TRUST),
        "last_debate_winner": _brain_debate_last_winner,
    }

# ── Local Modules ─────────
try:
    from modules.hf_brain import HFBrain
except Exception as _e:
    log.warning(f"HFBrain unavailable: {_e}")
    HFBrain = None

try:
    from modules.self_researcher import SelfResearcher
except Exception as _e:
    log.warning(f"SelfResearcher unavailable: {_e}")
    SelfResearcher = None

try:
    from modules.self_healer import SelfHealer
except Exception as _e:
    log.warning(f"SelfHealer unavailable: {_e}")
    SelfHealer = None

try:
    from modules.self_idea_implementation import SelfIdeaImplementation
except Exception as _e:
    log.warning(f"SelfIdeaImplementation unavailable: {_e}")
    SelfIdeaImplementation = None

try:
    from modules.reflect import ReflectModule
except Exception as _e:
    log.warning(f"ReflectModule unavailable: {_e}")
    ReflectModule = None

try:
    from modules.self_teacher import SelfTeacher
except Exception as _e:
    log.warning(f"SelfTeacher unavailable: {_e}")
    SelfTeacher = None

try:
    from modules.internet_manager import InternetManager
except Exception as _e:
    log.warning(f"InternetManager unavailable: {_e}")
    InternetManager = None

try:
    from niblit_tools.serpex_api import niblit_serpex_search as _niblit_serpex_search
    from niblit_tools.serpex_api import NIBLIT_SERPEX_TOOL as _NIBLIT_SERPEX_TOOL
    _SERPEX_TOOL_AVAILABLE = True
except Exception as _e:
    log.debug(f"niblit_serpex_search unavailable: {_e}")
    _niblit_serpex_search = None  # type: ignore[assignment]
    _NIBLIT_SERPEX_TOOL = None  # type: ignore[assignment]
    _SERPEX_TOOL_AVAILABLE = False

try:
    from niblit_memory import LocalDB, _writable_path as _mem_writable_path
except Exception as _e:
    log.warning(f"LocalDB unavailable: {_e}")
    LocalDB = None
    def _mem_writable_path(filename, env_var=None):  # type: ignore[misc]
        return filename
# pylint: enable=invalid-name

# ── NiblitCloudBrain ─────────

class NiblitCloudBrain:
    """Wrapper for a remote Niblit cloud-server inference endpoint.

    Connects to a niblit-cloud-server instance (a dedicated Niblit deployment
    configured for inference) and proxies LLM generation requests to it.

    The wrapper tries endpoints in this order for each request:

    1. ``POST /v1/chat/completions`` — OpenAI-compatible format (returned by
       the ``/v1/chat/completions`` route added to ``app.py``).
    2. ``POST /chat/completions`` — alternate OpenAI path.
    3. ``POST /chat`` — Niblit native API ({"text": "..."} → {"reply": "..."})
       exposed by all Niblit deployments.

    Designed for Fly.io deployments where:
    - Main Niblit app runs on port 8080 (uvicorn / ``app.py``).
    - niblit-cloud-server provides inference at ``NIBLIT_LLAMA_SERVER_URL``
      (default ``http://0.0.0.0:8000``).

    Environment variables
    ---------------------
    NIBLIT_CLOUD_SERVER_URL
        Base URL of the cloud server.
        Default: ``https://niblit-cloud-server.fly.dev``
    NIBLIT_LLAMA_SERVER_TIMEOUT
        Per-request HTTP timeout in seconds.
        Default: ``300``
    NIBLIT_API_KEY
        Optional API key forwarded as ``X-API-Key`` header.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: Optional[int] = None,
        api_key: Optional[str] = None,
    ) -> None:
        from modules.internet import _cloud_base_url
        import urllib.request as _ur  # noqa: F401 — ensure available in methods

        self.base_url = _cloud_base_url(base_url)
        while self.base_url.lower().endswith("/v1"):
            self.base_url = self.base_url[:-3].rstrip("/")
        self.timeout = int(
            timeout
            if timeout is not None
            else os.environ.get("NIBLIT_LLAMA_SERVER_TIMEOUT", "300")
        )
        self.api_key = api_key or os.environ.get("NIBLIT_API_KEY", "")
        self._available: Optional[bool] = None

    # ── Connectivity ──────────────────────────────────────────────────────────

    def is_available(self) -> bool:
        """Return ``True`` if the cloud server is reachable at ``/health``."""
        if self._available is None:
            self._available = self._probe()
        return bool(self._available)

    def reset_probe(self) -> None:
        """Force re-probe on the next :meth:`is_available` call."""
        self._available = None

    def _probe(self) -> bool:
        import httpx
        try:
            with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
                response = client.get(self.base_url + "/health", headers=self._headers())
            return 200 <= response.status_code < 300
        except Exception:
            return False

    # ── Headers ───────────────────────────────────────────────────────────────

    def _headers(self) -> Dict[str, str]:
        h: Dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            h["X-API-Key"] = self.api_key
        core_service_token = os.environ.get("NIBLIT_CORE_SERVICE_TOKEN", "").strip()
        if core_service_token:
            h["X-Niblit-Service-Token"] = core_service_token
        from modules.task_admission import delegation_headers
        h.update(delegation_headers())
        return h

    def _request_json(self, path: str, payload: Optional[dict] = None) -> dict:
        """Perform one authenticated, no-proxy, no-redirect Cloud request."""
        import httpx

        try:
            with httpx.Client(timeout=self.timeout, trust_env=False,
                              follow_redirects=False) as client:
                response = client.request(
                    "POST" if payload is not None else "GET",
                    self.base_url + path,
                    headers=self._headers(),
                    json=payload,
                )
            if 300 <= response.status_code < 400:
                raise RuntimeError("cloud_redirect_refused")
            if response.status_code < 200 or response.status_code >= 300:
                raise RuntimeError(
                    f"cloud_http_{response.status_code}:{response.text[:500]}"
                )
            try:
                result = response.json()
            except ValueError as exc:
                raise RuntimeError("cloud_invalid_json") from exc
            if not isinstance(result, dict):
                raise RuntimeError("cloud_invalid_response_shape")
            return result
        except RuntimeError:
            raise
        except httpx.TimeoutException as exc:
            raise RuntimeError("inference_timeout") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"cloud_unreachable:{type(exc).__name__}") from exc
        except Exception as exc:
            raise RuntimeError(f"cloud_unreachable:{type(exc).__name__}") from exc

    async def health(self) -> dict:
        return await asyncio.to_thread(self._request_json, "/health")

    async def runtime_status(self) -> dict:
        return await asyncio.to_thread(self._request_json, "/v1/runtime/status")

    def list_models_sync(self) -> dict:
        """Read the executable Cloud model inventory without loading a model."""
        return self._request_json("/v1/models")

    def model_catalog_sync(self) -> dict:
        """Read Cloud's detailed model registry and configured default."""
        return self._request_json("/v1/models/detail")

    def model_identity_sync(self, model_id: str, *, include_weights_digest: bool = False) -> dict:
        """Read one registered model's artifact identity; digesting is opt-in."""
        from urllib.parse import quote

        selected = str(model_id or "").strip()
        if not selected or len(selected) > 160:
            raise ValueError("model_id must contain 1 to 160 characters")
        path = f"/v1/models/{quote(selected, safe='')}/identity"
        if include_weights_digest:
            path += "?include_weights_digest=true"
        return self._request_json(path)

    def chat_completion_sync(self, payload: dict) -> dict:
        """Run one inference through Cloud's governed Core delegation contract."""
        from modules.task_admission import admitted

        with admitted('core_inference'):
            return self._request_json('/v1/chat/completions', payload)

    async def list_models(self) -> dict:
        return await asyncio.to_thread(self.list_models_sync)

    async def chat_completion(self, payload: dict) -> dict:
        return await asyncio.to_thread(self.chat_completion_sync, payload)

    def _open_stream(self, payload: dict):
        import json as _json
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            self.base_url + "/v1/chat/completions",
            data=_json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={**self._headers(), "Accept": "text/event-stream"},
        )
        try:
            # Never forward API/delegation credentials through ambient proxies
            # or follow a redirect to another authority.
            redirect_handler = urllib.request.HTTPRedirectHandler()
            redirect_handler.redirect_request = lambda *args, **kwargs: None
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), redirect_handler
            )
            return opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"cloud_http_{exc.code}:{detail[:500]}") from exc
        except TimeoutError as exc:
            raise RuntimeError("inference_timeout") from exc
        except Exception as exc:
            raise RuntimeError(f"cloud_unreachable:{exc}") from exc

    async def stream_chat_completion(self, payload: dict) -> AsyncIterator[bytes]:
        """Pass Cloud SSE through without buffering the complete response."""
        response = await self.open_chat_stream(payload)
        try:
            while True:
                line = await asyncio.to_thread(response.readline)
                if not line:
                    break
                yield line
        finally:
            response.close()

    async def open_chat_stream(self, payload: dict):
        """Open a Cloud SSE response before Core starts its HTTP response."""
        return await asyncio.to_thread(self._open_stream, payload)

    async def iter_chat_stream(self, response) -> AsyncIterator[bytes]:
        """Read an already-open Cloud SSE response until completion/cancel."""
        try:
            while True:
                line = await asyncio.to_thread(response.readline)
                if not line:
                    break
                yield line
        finally:
            response.close()

    # ── Generation ────────────────────────────────────────────────────────────

    def chat(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        max_tokens: int = _DEFAULT_CLOUD_MAX_TOKENS,
    ) -> str:
        """Send a generation request to the cloud server and return the text.

        Tries ``POST /v1/chat/completions`` (OpenAI format), then
        ``POST /chat/completions``, then ``POST /chat`` (Niblit native).
        Returns an error string on failure — never raises.
        """
        # pylint: disable=too-many-locals
        import json as _json
        import urllib.error
        import urllib.request

        messages: list = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        openai_payload = _json.dumps(
            {"model": "niblit", "messages": messages, "max_tokens": max_tokens}
        ).encode("utf-8")

        for path in ("/v1/chat/completions", "/chat/completions"):
            req = urllib.request.Request(
                self.base_url + path,
                data=openai_payload,
                method="POST",
                headers=self._headers(),
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = _json.loads(resp.read().decode("utf-8"))
                content = data["choices"][0]["message"]["content"]
                log.debug("[NiblitCloudBrain] %s → %r", path, content[:60])
                return content.strip() or "[NiblitCloudBrain: empty response]"
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    continue
                log.debug("[NiblitCloudBrain] %s HTTPError: %s", path, exc)
                return "[NiblitCloudBrain error: HTTP error on inference endpoint]"
            except Exception:
                pass

        bridge_payload = {
            "message_type": "ai.inference.requested",
            "source": "niblit",
            "target": "niblit-cloud-server",
            "schema_version": "1.0",
            "correlation_id": os.urandom(4).hex(),
            "payload": {
                "model_id": "local",
                "prompt": prompt,
                "context": {"system_prompt": system_prompt or ""},
            },
        }
        bridge_req = urllib.request.Request(
            self.base_url + "/v1/bridge/inference",
            data=_json.dumps(bridge_payload).encode("utf-8"),
            method="POST",
            headers=self._headers(),
        )
        try:
            with urllib.request.urlopen(bridge_req, timeout=self.timeout) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            reply = (
                data.get("payload", {}).get("response_text")
                or data.get("reply")
                or data.get("response")
                or data.get("content")
                or data.get("text")
                or ""
            )
            log.debug("[NiblitCloudBrain] /v1/bridge/inference → %r", reply[:60])
            return reply.strip() or "[NiblitCloudBrain: empty reply]"
        except Exception as exc:
            log.debug("[NiblitCloudBrain] /v1/bridge/inference error: %s", exc)
            # Niblit native /chat fallback
            text_input = (system_prompt + "\n\n" + prompt) if system_prompt else prompt
            niblit_payload = _json.dumps({"text": text_input}).encode("utf-8")
            req = urllib.request.Request(
                self.base_url + "/chat",
                data=niblit_payload,
                method="POST",
                headers=self._headers(),
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = _json.loads(resp.read().decode("utf-8"))
                reply = (
                    data.get("reply")
                    or data.get("response")
                    or data.get("content")
                    or data.get("text")
                    or ""
                )
                log.debug("[NiblitCloudBrain] /chat → %r", reply[:60])
                return reply.strip() or "[NiblitCloudBrain: empty reply]"
            except Exception as exc2:
                log.debug("[NiblitCloudBrain] /chat error: %s", exc2)
                return "[NiblitCloudBrain error: unexpected error calling /chat]"

    def ask(
        self,
        prompt: str,
        context: str = "",
        system_prompt: Optional[str] = None,
        max_tokens: int = _DEFAULT_CLOUD_MAX_TOKENS,
    ) -> str:
        """Convenience wrapper: prepend *context* then call :meth:`chat`."""
        full = (context.strip() + "\n\n" + prompt.strip()) if context.strip() else prompt
        return self.chat(full, system_prompt=system_prompt, max_tokens=max_tokens)


# Lazily initialised singleton for callers that import NiblitCloudBrain.
_cloud_brain_instance: Optional[NiblitCloudBrain] = None
_cloud_brain_lock = threading.Lock()

def get_niblit_cloud_brain() -> NiblitCloudBrain:
    """Return the process-wide :class:`NiblitCloudBrain` singleton."""
    global _cloud_brain_instance  # pylint: disable=global-statement
    if _cloud_brain_instance is None:
        with _cloud_brain_lock:
            if _cloud_brain_instance is None:
                _cloud_brain_instance = NiblitCloudBrain()
    return _cloud_brain_instance


def hf_query(prompt: str) -> str:
    """Optional HuggingFace query used by the legacy orchestrator path.

    Live inference uses the local/Cloud brain.  This helper stays available
    for callers that still ask for an explicit HuggingFace query and returns
    a short truthful marker when the optional token is not configured.
    """
    try:
        from modules.hf_brain import HFBrain
        hf = HFBrain(None)
        if not getattr(hf, "enabled", False):
            return "[HF query unavailable: no HF token configured]"
        return hf.ask_single(prompt) or "[No response]"
    except Exception as exc:
        log.debug("hf_query failed: %s", exc)
        return "[HF query unavailable]"


def set_cloud_brain_url(url: str) -> NiblitCloudBrain:
    """Switch the cloud-brain server URL at runtime.

    Updates ``NIBLIT_CLOUD_SERVER_URL`` in the environment and re-points
    (or recreates) the :class:`NiblitCloudBrain` singleton to *url*.
    The new URL is also written to the environment so that any child
    processes inherit it.

    Parameters
    ----------
    url:
        Base URL of the target server (e.g. ``"https://niblit-cloud-server.fly.dev"``).

    Returns
    -------
    The updated :class:`NiblitCloudBrain` singleton.
    """
    global _cloud_brain_instance  # pylint: disable=global-statement

    url = url.strip().rstrip("/")
    os.environ["NIBLIT_CLOUD_SERVER_URL"] = url

    with _cloud_brain_lock:
        if _cloud_brain_instance is None:
            _cloud_brain_instance = NiblitCloudBrain(base_url=url)
        else:
            _cloud_brain_instance.base_url = url
            _cloud_brain_instance.reset_probe()

    log.info("[NiblitCloudBrain] server URL updated to %s", url)
    return _cloud_brain_instance

# ── BrainTrainer ─────────