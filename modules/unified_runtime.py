#!/usr/bin/env python3
"""Unified cognitive runtime composition layer for Niblit.

This module does not replace existing subsystems. It composes them behind one
runtime-facing abstraction so UI, API, orchestration, providers, telemetry,
and state can interact through normalized contracts.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.cognitive_contract import (
    CognitiveKnowledgeRecord,
    CognitiveObservationRecord,
    CognitiveReflectionRecord,
    is_significant_cognitive_event,
    normalize_event_envelope,
)
from modules.adaptive_market_cognition import AdaptiveMarketCognitionLayer
from modules.adaptive_retrieval_cognition import AdaptiveRetrievalCognition
from modules.cognitive_episode import CognitiveEpisodeManager, RuntimeSignificanceEngine
from modules.hypothesis_engine import HypothesisEngine
from modules.legacy_cognition_recovery import LegacyCognitionRecoveryAnalyzer

log = logging.getLogger("Niblit.UnifiedRuntime")
_DEFAULT_PROVIDER_MAX_TOKENS = int(
    os.getenv("NIBLIT_PROVIDER_MAX_TOKENS", os.getenv("NIBLIT_LOCAL_MAX_NEW", "512"))
)

MAX_EVENT_BUFFER = 2000
MAX_TELEMETRY_HISTORY = 200
MAX_COMMAND_HISTORY = 500
CMD_PREFIX_RUNTIME_PROVIDER = "runtime provider "
CMD_PREFIX_RUNTIME_INFER = "runtime infer "
_RETRIEVAL_PREFIXES = ("retrieval", "memory-retrieval", "adaptive-retrieval", "cognition-retrieval")

# A market turn is already stored by the market pipeline (Core's ingestion outbox,
# scoped by symbol/venue/timeframe/mode/account). Writing the same turn again as a
# generic conversation episode and observation duplicates it, so those sinks skip it.
_MARKET_METADATA_KEYS = ("market_analysis", "market_memory")
_MARKET_INGEST_EVENTS = frozenset({"market_episode.ingested", "trade_reflection.ingested"})


def _is_market_execution(event_type: str, payload: dict[str, Any]) -> bool:
    """Whether an event is an already-stored market turn.

    Market executions carry their market evidence in payload ``metadata``; the
    ingestion events (Lean reflections/episodes) arrive as bare records, so the
    event type is the only discriminator available for them.
    """
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and any(key in metadata for key in _MARKET_METADATA_KEYS):
        return True
    return event_type in _MARKET_INGEST_EVENTS


def _utc_ts() -> float:
    return time.time()


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass
class RuntimeEvent:
    id: int
    type: str
    source: str
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=_utc_ts)
    significance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["timestamp"] = _iso_now()
        return out


@dataclass
class RuntimeState:
    active_provider: str = "qwen"
    runtime_mode: str = "api"
    loaded_models: list[str] = field(default_factory=list)
    active_agents: list[str] = field(default_factory=list)
    cognitive_sessions: list[dict[str, Any]] = field(default_factory=list)
    sidebar_state: dict[str, Any] = field(default_factory=dict)
    command_history: list[str] = field(default_factory=list)
    telemetry_snapshots: list[dict[str, Any]] = field(default_factory=list)
    runtime_config: dict[str, Any] = field(default_factory=dict)
    deployment: dict[str, Any] = field(default_factory=dict)
    cognitive_episodes: list[dict[str, Any]] = field(default_factory=list)
    cognitive_reflections: list[dict[str, Any]] = field(default_factory=list)
    cognitive_compression: dict[str, Any] = field(default_factory=dict)
    cognitive_datasets: dict[str, Any] = field(default_factory=dict)
    confidence_summary: dict[str, Any] = field(default_factory=dict)
    cognition_recovery: dict[str, Any] = field(default_factory=dict)
    market_intelligence: dict[str, Any] = field(default_factory=dict)
    hypothesis_intelligence: dict[str, Any] = field(default_factory=dict)
    market_knowledge_graph: dict[str, Any] = field(default_factory=dict)
    contradiction_dashboard: dict[str, Any] = field(default_factory=dict)
    capabilities: list[dict[str, Any]] = field(default_factory=list)
    capability_summary: dict[str, Any] = field(default_factory=dict)
    foundation_status: dict[str, Any] = field(default_factory=dict)
    runtime_dialogue: list[dict[str, Any]] = field(default_factory=list)
    understanding_layer: dict[str, Any] = field(default_factory=dict)
    memory_layers: dict[str, Any] = field(default_factory=dict)
    model_manager: dict[str, Any] = field(default_factory=dict)
    governance: dict[str, Any] = field(default_factory=dict)
    last_updated_at: float = field(default_factory=_utc_ts)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeState:
        keys = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in data.items() if k in keys})


def _apply_provider_model_identity(
    state: RuntimeState,
    provider_status: dict[str, Any],
    model_manager_state: dict[str, Any],
) -> None:
    """Keep provider identity distinct from the model-manager's selected model."""
    state.active_provider = str(
        provider_status.get("active_provider") or state.active_provider
    )
    state.model_manager = dict(model_manager_state or {})


class RuntimeEventBus:
    """Thread-safe event bus with replay for UI/runtime consumers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: list[RuntimeEvent] = []
        self._seq = 0
        self._counts: dict[str, int] = {}
        self._handlers: list[Any] = []
        self._dropped_events = 0
        self._unconsumed_events = 0
        self._timestamps: deque[float] = deque(maxlen=1024)
        self._significance = RuntimeSignificanceEngine()

    def subscribe(self, handler: Any) -> None:
        with self._lock:
            if handler not in self._handlers:
                self._handlers.append(handler)

    def emit(self, event_type: str, source: str, payload: dict[str, Any] | None = None) -> RuntimeEvent:
        with self._lock:
            signaled_payload = dict(payload or {})
            significance = self._significance.score_event(event_type, source, signaled_payload)
            self._seq += 1
            event = RuntimeEvent(
                id=self._seq,
                type=event_type,
                source=source,
                payload=signaled_payload,
                significance=significance,
            )
            self._events.append(event)
            if len(self._events) > MAX_EVENT_BUFFER:
                self._events = self._events[-MAX_EVENT_BUFFER:]
            self._counts[event_type] = self._counts.get(event_type, 0) + 1
            handlers = list(self._handlers)
            self._timestamps.append(time.time())
            if not handlers:
                self._unconsumed_events += 1

        for handler in handlers:
            try:
                handler(event)
            except Exception as exc:
                with self._lock:
                    self._dropped_events += 1
                log.debug("RuntimeEventBus handler error: %s", exc)
        return event

    def events(self, *, since: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            filtered = [e.to_dict() for e in self._events if e.id > since]
        return filtered[: max(1, min(limit, 500))]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            throughput = sum(1 for ts in self._timestamps if now - ts <= 60.0)
            return {
                "event_counts": dict(self._counts),
                "last_event_id": self._seq,
                "dropped_events": self._dropped_events,
                "unconsumed_events": self._unconsumed_events,
                "throughput_last_minute": throughput,
                "significance": self._significance.summary(),
            }


class ProviderRuntimeManager:
    """Provider-agnostic runtime manager with normalized outputs."""

    _DEFAULT_CAPS: dict[str, dict[str, Any]] = {
        "qwen": {
            "local": True,
            "streaming": False,
            "reasoning": "medium",
            "cost_tier": "low",
            "max_context": 16384,
            "provider_type": "local",
        },
        "local_llama": {
            "local": True,
            "streaming": False,
            "reasoning": "medium",
            "cost_tier": "low",
            "max_context": 16384,
            "provider_type": "local",
        },
        "hf": {
            "local": False,
            "streaming": False,
            "reasoning": "medium",
            "cost_tier": "medium",
            "max_context": 8192,
            "provider_type": "cloud",
        },
        "anthropic": {
            "local": False,
            "streaming": True,
            "reasoning": "high",
            "cost_tier": "high",
            "max_context": 200000,
            "provider_type": "cloud",
        },
        "ruflo": {
            "local": False,
            "streaming": True,
            "reasoning": "high",
            "cost_tier": "medium",
            "max_context": 32768,
            "provider_type": "bridge",
        },
        "openai_compatible": {
            "local": False,
            "streaming": True,
            "reasoning": "high",
            "cost_tier": "medium",
            "max_context": 128000,
            "provider_type": "openai_compatible",
        },
    }

    def __init__(
        self,
        event_bus: RuntimeEventBus,
        adaptive_retrieval: AdaptiveRetrievalCognition | None = None,
        market_cognition: AdaptiveMarketCognitionLayer | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._event_bus = event_bus
        self._adaptive_retrieval = adaptive_retrieval
        self._market_cognition = market_cognition
        self._providers: dict[str, dict[str, Any]] = {
            name: dict(caps) for name, caps in self._DEFAULT_CAPS.items()
        }
        self._health: dict[str, dict[str, Any]] = {
            name: {"healthy": True, "latency_ms": None, "last_error": None}
            for name in self._providers
        }
        self._active_provider = os.environ.get("NIBLIT_LLM_PROVIDER", "qwen").strip().lower() or "qwen"
        self._last_capability_status: dict[str, bool] = {}

    def register_provider(self, name: str, capabilities: dict[str, Any]) -> None:
        pname = name.strip().lower()
        if not pname:
            return
        with self._lock:
            self._providers[pname] = dict(capabilities or {})
            self._health.setdefault(pname, {"healthy": True, "latency_ms": None, "last_error": None})
        self._event_bus.emit("provider.registered", "ProviderRuntimeManager", {"provider": pname, "capabilities": capabilities})

    def set_active(self, provider: str) -> str:
        p = provider.strip().lower()
        if p not in self._providers:
            return f"❌ Unknown provider '{provider}'"
        with self._lock:
            self._active_provider = p
        self._event_bus.emit("provider.switched", "ProviderRuntimeManager", {"active_provider": p})
        try:
            from modules.llm_provider_manager import get_llm_provider_manager

            mgr = get_llm_provider_manager()
            if p in {"qwen", "hf", "anthropic", "ruflo"}:
                mgr.switch(p)
        except Exception:
            pass
        return f"✅ Active provider set to **{p}**"

    def _manager_status(self) -> dict[str, Any]:
        try:
            from modules.llm_provider_manager import get_llm_provider_manager

            manager = get_llm_provider_manager()
            cached = (
                getattr(manager, "_cached_status", None)
                or getattr(manager, "_status_cache", None)
                or {}
            )
            if cached:
                return dict(cached)
            hf = getattr(manager, "_hf_brain", None)
            claude = getattr(manager, "_claude", None)
            local = getattr(manager, "_local_brain", None)
            ruflo = getattr(manager, "_ruflo", None)
            return {
                "active": str(getattr(manager, "active", "") or "").lower(),
                "hf": hf is not None and bool(getattr(hf, "enabled", False)) and bool(getattr(hf, "token", None)),
                "anthropic": claude is not None and bool(getattr(claude, "is_available", lambda: False)()),
                "qwen": local is not None,
                "llama3": local is not None,
                "ruflo": ruflo is not None and bool(getattr(ruflo, "is_available", lambda: False)()),
                "qwen_model": getattr(local, "model_name", "n/a") if local is not None else "n/a",
                "hf_model": getattr(hf, "model", "n/a") if hf is not None else "n/a",
                "anthropic_model": getattr(claude, "_model", "n/a") if claude is not None else "n/a",
                "ruflo_model": getattr(ruflo, "model", "n/a") if ruflo is not None else "n/a",
            }
        except Exception:
            return {}

    def status(self) -> dict[str, Any]:
        s = self._manager_status()
        with self._lock:
            active = s.get("active", self._active_provider)
            self._active_provider = active
            for p in ("qwen", "hf", "anthropic", "ruflo"):
                if p in self._health:
                    ok = bool(s.get(p, True))
                    previous_ok = self._last_capability_status.get(p)
                    self._health[p]["healthy"] = ok
                    if not ok and not self._health[p].get("last_error"):
                        self._health[p]["last_error"] = "unavailable"
                    if previous_ok is None or previous_ok != ok:
                        self._last_capability_status[p] = ok
                        self._event_bus.emit(
                            "provider.capability.changed",
                            "ProviderRuntimeManager",
                            {"provider": p, "healthy": ok, "active_provider": self._active_provider},
                        )
            return {
                "active_provider": self._active_provider,
                "providers": {k: dict(v) for k, v in self._providers.items()},
                "health": {k: dict(v) for k, v in self._health.items()},
                "manager_status": s,
            }

    def _route_provider(
        self,
        *,
        task_type: str,
        local_first: bool,
        offline_mode: bool,
        context_window: int | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        scores: list[dict[str, Any]] = []
        status = self.status()
        active = status["active_provider"]

        for name, caps in status["providers"].items():
            health = status["health"].get(name, {})
            score = 0.0
            if name == active:
                score += 1.0
            if health.get("healthy", True):
                score += 1.0
            if local_first and caps.get("local"):
                score += 2.0
            if offline_mode and caps.get("local"):
                score += 4.0
            if task_type in {"fast", "simple"} and caps.get("cost_tier") == "low":
                score += 1.2
            if task_type in {"deep", "reasoning"} and caps.get("reasoning") == "high":
                score += 2.0
            if context_window and int(caps.get("max_context", 0)) >= context_window:
                score += 1.5
            if context_window and int(caps.get("max_context", 0)) < context_window:
                score -= 1.0
            scores.append({"provider": name, "score": round(score, 3)})

        scores.sort(key=lambda x: x["score"], reverse=True)
        selected = scores[0]["provider"] if scores else active
        return selected, scores

    def generate(
        self,
        prompt: str,
        *,
        core: Any | None = None,
        task_type: str = "general",
        context: str = "",
        context_window: int | None = None,
        local_first: bool = True,
        offline_mode: bool = False,
        max_tokens: int = _DEFAULT_PROVIDER_MAX_TOKENS,
    ) -> dict[str, Any]:
        selected, scores = self._route_provider(
            task_type=task_type,
            local_first=local_first,
            offline_mode=offline_mode,
            context_window=context_window,
        )
        retrieval_bundle = None
        market_bundle = None
        if self._adaptive_retrieval is not None:
            try:
                retrieval_bundle = self._adaptive_retrieval.build_retrieval_bundle(
                    query=prompt,
                    core=core,
                    runtime_mode="api",
                )
                bias = retrieval_bundle.provider_routing_bias or {}
                reasoning_boost = float(bias.get("reasoning_boost") or 0.0)
                local_boost = float(bias.get("local_boost") or 0.0)
                confidence_penalty = float(bias.get("confidence_penalty") or 0.0)
                adjusted_scores: list[dict[str, Any]] = []
                for row in scores:
                    provider = str(row.get("provider", ""))
                    caps = self._providers.get(provider, {})
                    adjusted = float(row.get("score", 0.0))
                    if caps.get("reasoning") == "high":
                        adjusted += reasoning_boost
                    if caps.get("local"):
                        adjusted += local_boost
                    adjusted -= confidence_penalty
                    adjusted_scores.append({"provider": provider, "score": round(adjusted, 3)})
                adjusted_scores.sort(key=lambda x: x["score"], reverse=True)
                if adjusted_scores:
                    selected = adjusted_scores[0]["provider"]
                    scores = adjusted_scores
                if retrieval_bundle.context:
                    context = f"{context}\n\n{retrieval_bundle.context}".strip()
            except Exception as exc:
                log.debug("adaptive retrieval bundle failed: %s", exc)
        if self._market_cognition is not None:
            try:
                market_bundle = self._market_cognition.build_market_retrieval_bundle(
                    query=prompt,
                    core=core,
                    runtime_mode="api",
                )
                bias = market_bundle.provider_routing_bias or {}
                reasoning_boost = float(bias.get("reasoning_boost", 0.0) or 0.0)
                local_boost = float(bias.get("local_boost", 0.0) or 0.0)
                confidence_penalty = float(bias.get("confidence_penalty", 0.0) or 0.0)
                adjusted_scores: list[dict[str, Any]] = []
                for row in scores:
                    provider = str(row.get("provider", ""))
                    caps = self._providers.get(provider, {})
                    adjusted = float(row.get("score", 0.0))
                    if caps.get("reasoning") == "high":
                        adjusted += reasoning_boost
                    if caps.get("local"):
                        adjusted += local_boost
                    if caps.get("reasoning") == "low":
                        adjusted -= confidence_penalty
                    adjusted_scores.append({"provider": provider, "score": round(adjusted, 3)})
                adjusted_scores.sort(key=lambda x: x["score"], reverse=True)
                if adjusted_scores:
                    selected = adjusted_scores[0]["provider"]
                    scores = adjusted_scores
                if market_bundle.context:
                    context = f"{context}\n\n{market_bundle.context}".strip()
            except Exception as exc:
                log.debug("adaptive market cognition bundle failed: %s", exc)
        started = time.perf_counter()
        self._event_bus.emit("provider.started", "ProviderRuntimeManager", {"provider": selected, "task_type": task_type})
        self._event_bus.emit(
            "routing.decision",
            "ProviderRuntimeManager",
            {
                "provider": selected,
                "scores": scores,
                "local_first": local_first,
                "offline_mode": offline_mode,
                "context_window": context_window,
            },
        )

        text = ""
        error = None
        try:
            if selected in {"qwen", "local_llama"}:
                try:
                    from modules.runtime_router_v2 import NiblitUnifiedRuntimeRouterV2

                    rr = NiblitUnifiedRuntimeRouterV2()
                    sig = inspect.signature(rr.generate)
                    kwargs: dict[str, Any] = {"prompt": prompt, "context": context}
                    if "max_tokens" in sig.parameters:
                        kwargs["max_tokens"] = max_tokens
                    if "context_policy" in sig.parameters:
                        kwargs["context_policy"] = {
                            "target_context_window": context_window
                            or int(
                                os.getenv(
                                    "NIBLIT_RUNTIME_CONTEXT_TARGET",
                                    os.getenv("NIBLIT_GGUF_N_CTX", "16384"),
                                )
                            ),
                            "runtime_source": "unified_runtime",
                        }
                    text = rr.generate(**kwargs)
                except Exception:
                    text = ""
            if not text:
                try:
                    from modules.llm_provider_manager import get_llm_provider_manager

                    mgr = get_llm_provider_manager()
                    if selected in {"qwen", "hf", "anthropic", "ruflo"}:
                        mgr.switch(selected)
                    text = mgr.ask(prompt=prompt, system=context, max_tokens=max_tokens) or ""
                except Exception:
                    text = ""
            if not text:
                raise RuntimeError("no provider returned a response")
        except Exception as exc:
            error = str(exc)

        latency_ms = round((time.perf_counter() - started) * 1000, 3)
        with self._lock:
            health = self._health.setdefault(selected, {"healthy": True, "latency_ms": None, "last_error": None})
            health["latency_ms"] = latency_ms
            health["healthy"] = error is None
            health["last_error"] = error

        if error:
            self._event_bus.emit("provider.failed", "ProviderRuntimeManager", {"provider": selected, "error": error})
        else:
            self._event_bus.emit("provider.completed", "ProviderRuntimeManager", {"provider": selected, "latency_ms": latency_ms})
        if self._adaptive_retrieval is not None:
            try:
                self._adaptive_retrieval.update_runtime_outcome(query=prompt, response_text=text, error=error)
            except Exception as exc:
                log.debug("adaptive retrieval runtime update failed: %s", exc)
        if self._market_cognition is not None:
            try:
                self._market_cognition.update_runtime_outcome(query=prompt, response_text=text, error=error)
            except Exception as exc:
                log.debug("adaptive market cognition runtime update failed: %s", exc)

        return {
            "stream_format": "niblit.runtime.stream.v1",
            "type": "inference.result",
            "provider": selected,
            "status": "ok" if error is None else "error",
            "text": text if error is None else "",
            "error": error,
            "telemetry": {
                "latency_ms": latency_ms,
                "provider_health": self._health.get(selected, {}),
                "task_type": task_type,
                "adaptive_retrieval": retrieval_bundle.telemetry if retrieval_bundle is not None else {},
                "market_intelligence": market_bundle.telemetry if market_bundle is not None else {},
            },
            "tokens": {
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
            },
            "scores": scores,
            "timestamp": _iso_now(),
        }


class RuntimeTelemetryManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._history: list[dict[str, Any]] = []

    def snapshot(
        self,
        *,
        core: Any,
        state: RuntimeState,
        provider_status: dict[str, Any],
        event_stats: dict[str, Any],
        cognitive_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        import threading as _threading

        facts_count = None
        if core is not None:
            try:
                facts_count = len(core.db.list_facts(limit=500))
            except Exception:
                facts_count = None

        ale_data: dict[str, Any] | None = None
        event_observability: dict[str, Any] = {}
        module_event_observability: dict[str, Any] = {}
        cognition_metrics: dict[str, Any] = {}
        live_ingestion: dict[str, Any] = {}
        if core is not None:
            ale = getattr(core, "autonomous_engine", None)
            if ale is not None:
                ale_data = {
                    "running": bool(getattr(ale, "running", False)),
                    "cycle": int(getattr(ale, "_cycle_count", 0)),
                    "topic": ale.get_current_topic() if hasattr(ale, "get_current_topic") else None,
                }
            try:
                rm = getattr(core, "runtime_manager", None)
                if rm is not None and hasattr(rm, "event_bus") and hasattr(rm.event_bus, "observability_report"):
                    event_observability = rm.event_bus.observability_report()
            except Exception:
                event_observability = {}
        try:
            from modules.event_bus import get_event_bus

            bus = get_event_bus()
            if hasattr(bus, "observability_report"):
                module_event_observability = bus.observability_report()
        except Exception:
            module_event_observability = {}
        try:
            from modules.knowledge_gap_cognition import get_cognition_escalation_layer

            cognition_metrics = get_cognition_escalation_layer().metrics()
        except Exception:
            cognition_metrics = {}
        try:
            from modules.governed_live_cognition import get_governed_live_cognition_collector

            live_ingestion = get_governed_live_cognition_collector().status()
        except Exception:
            live_ingestion = {}

        snap = {
            "stream_format": "niblit.runtime.stream.v1",
            "type": "telemetry.update",
            "timestamp": _iso_now(),
            "runtime_mode": state.runtime_mode,
            "active_provider": state.active_provider,
            "threads": len(_threading.enumerate()),
            "facts_count": facts_count,
            "ale": ale_data,
            "event_bus": event_stats,
            "event_observability": event_observability,
            "module_event_observability": module_event_observability,
            "provider_health": provider_status.get("health", {}),
            "cognition": cognition_metrics,
            "cognitive_runtime": dict(cognitive_status or {}),
            "live_ingestion": live_ingestion,
            "deployment": dict(state.deployment),
        }
        with self._lock:
            self._history.append(dict(snap))
            if len(self._history) > 200:
                self._history = self._history[-200:]
        return snap

    def history(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            return self._history[-max(1, min(limit, 200)) :]


def resolve_cloud_backend_url(env: Mapping[str, str] | None = None) -> str:
    """Return the Cloud URL that Core inference actually uses.

    Core clients accept ``NIBLIT_CLOUD_SERVER_URL`` first and fall back to the
    configured primary port (default 8791). The older ``NIBLIT_CLOUD_URL`` name
    is also honoured so the status probe reports the same route as the clients.
    """
    values = os.environ if env is None else env
    for key in ("NIBLIT_CLOUD_SERVER_URL", "NIBLIT_CLOUD_URL", "NIBLIT_CLOUD_BASE_URL"):
        explicit = str(values.get(key) or "").strip()
        if explicit:
            return explicit.rstrip("/")
    try:
        port = int(str(values.get("NIBLIT_CLOUD_SERVER_PRIMARY_PORT") or "8791"))
    except ValueError:
        port = 8791
    return f"http://127.0.0.1:{port}"


def probe_cloud_runtime_identity(backend_url: str, *, timeout: float = 2.0) -> dict[str, Any]:
    """Read Cloud's model identity only from the explicitly allowlisted loopback API.

    This is a status probe, not a model-selection action. It never follows
    redirects or proxy settings and reports the configured Cloud default model
    separately from Core's local model-manager selection.
    """
    from urllib.parse import urlsplit
    from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
    import ipaddress

    class _NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    raw = str(backend_url or "").strip()
    if not raw:
        return {"status": "not_configured", "reason": "cloud_backend_url_missing"}
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if (
            parsed.scheme != "http" or not loopback or parsed.port != 8791
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            return {"status": "not_probed", "reason": "cloud_backend_not_allowlisted"}
        url = f"http://{parsed.netloc}/v1/runtime/status"
        request = Request(url, headers={"Accept": "application/json"})
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(request, timeout=max(0.2, min(float(timeout), 2.0))) as response:
            payload = json.loads(response.read(65536).decode("utf-8"))
        if not isinstance(payload, dict):
            return {"status": "unavailable", "reason": "cloud_status_invalid"}
        default_model = payload.get("default_model")
        model_id = (
            str(default_model.get("model_id") or "")
            if isinstance(default_model, dict) else ""
        )
        return {
            "status": "reachable" if model_id else "model_unreported",
            "runtime_name": str(payload.get("runtime") or ""),
            "version": str(payload.get("version") or ""),
            "phase": str(payload.get("phase") or ""),
            "default_model": model_id or None,
            "source": "/v1/runtime/status",
        }
    except Exception as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}


class DeploymentRuntimeManager:
    """Detect runtime topology/environment in a single normalized contract."""

    def detect(self) -> dict[str, Any]:
        env = "local"
        if os.environ.get("FLY_APP_NAME"):
            env = "fly"
        elif os.environ.get("RENDER"):
            env = "render"
        elif os.environ.get("VERCEL"):
            env = "vercel"
        elif os.environ.get("TERMUX_VERSION"):
            env = "termux"
        elif os.environ.get("WSL_DISTRO_NAME"):
            env = "wsl"

        mode = os.environ.get("NIBLIT_RUNTIME_MODE", "api").strip().lower() or "api"
        return {
            "environment": env,
            "runtime_mode": mode,
            "profile": os.environ.get("NIBLIT_RUNTIME_PROFILE", ""),
            "llm_backend": os.environ.get("NIBLIT_GGUF_BACKEND", ""),
            "llama_server_url": os.environ.get("NIBLIT_LLAMA_SERVER_URL", ""),
            "cloud_runtime_url": os.environ.get("NIBLIT_CLOUD_RUNTIME_URL", ""),
            "host": os.environ.get("HOSTNAME", ""),
        }


class CommandRuntime:
    """Central runtime-native command dispatcher."""

    def __init__(self, event_bus: RuntimeEventBus, provider_runtime: ProviderRuntimeManager) -> None:
        self._event_bus = event_bus
        self._provider_runtime = provider_runtime

    def dispatch(self, *, command: str, core: Any, state: RuntimeState) -> str:
        text = command.strip()
        if not text:
            return ""
        state.command_history.append(text)
        if len(state.command_history) > MAX_COMMAND_HISTORY:
            state.command_history = state.command_history[-MAX_COMMAND_HISTORY:]
        self._event_bus.emit("command.executed", "CommandRuntime", {"command": text})

        lower = text.lower()
        if lower.startswith(CMD_PREFIX_RUNTIME_PROVIDER):
            target = text[len(CMD_PREFIX_RUNTIME_PROVIDER) :].strip().lower()
            result = self._provider_runtime.set_active(target)
            state.active_provider = self._provider_runtime.status().get("active_provider", state.active_provider)
            return result
        if lower in {"runtime status", "runtime.status"}:
            return json.dumps(
                {
                    "runtime_mode": state.runtime_mode,
                    "active_provider": state.active_provider,
                    "deployment": state.deployment,
                    "commands": len(state.command_history),
                },
                indent=2,
                sort_keys=True,
            )
        if lower.startswith(CMD_PREFIX_RUNTIME_INFER):
            prompt = text[len(CMD_PREFIX_RUNTIME_INFER) :].strip()
            result = self._provider_runtime.generate(prompt=prompt, core=core, task_type="general", local_first=True)
            return result.get("text") or f"[runtime error] {result.get('error', 'inference failed')}"
        if lower.startswith(_RETRIEVAL_PREFIXES) or lower in _RETRIEVAL_PREFIXES:
            adaptive = getattr(self._provider_runtime, "_adaptive_retrieval", None)
            if adaptive is None:
                return "[adaptive-retrieval] unavailable"
            rendered = adaptive.render_command(text)
            return rendered or "[adaptive-retrieval] unknown command"

        if core is None:
            return "[error] core unavailable"
        cognitive = getattr(core, "_dispatch_cognitive_ingress", None)
        if callable(cognitive):
            try:
                routed = cognitive(text)
                if isinstance(routed, str) and routed.strip():
                    return routed
            except Exception:
                pass
        return str(core.handle(text))


class NiblitUnifiedRuntime:
    """One unified cognitive operating runtime for UI/API integration."""

    def __init__(self, state_file: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.runtime_id = f"unified-{uuid.uuid4().hex[:12]}"
        self._event_bus = RuntimeEventBus()
        self._module_bus_bridge_installed = False
        self.adaptive_retrieval = AdaptiveRetrievalCognition(self._event_bus.emit)
        self.market_cognition = AdaptiveMarketCognitionLayer(self._event_bus.emit)
        self.hypothesis_engine = HypothesisEngine(self._event_bus.emit)
        self.provider_runtime = ProviderRuntimeManager(
            self._event_bus,
            adaptive_retrieval=self.adaptive_retrieval,
            market_cognition=self.market_cognition,
        )
        self.telemetry_runtime = RuntimeTelemetryManager()
        self.deployment_runtime = DeploymentRuntimeManager()
        self.command_runtime = CommandRuntime(self._event_bus, self.provider_runtime)
        self.cognitive_runtime = CognitiveEpisodeManager(runtime_id=self.runtime_id)
        self.legacy_cognition_recovery = LegacyCognitionRecoveryAnalyzer()
        self._state_file = state_file or Path(
            os.environ.get("NIBLIT_UNIFIED_RUNTIME_STATE", os.path.join(os.getcwd(), "niblit_unified_runtime_state.json"))
        )
        self._state = RuntimeState()
        self._model_lock = threading.RLock()
        self._model_registry: dict[str, dict[str, Any]] = {}
        self._active_model: str = ""
        self._llama_lifecycle_owner = "model_manager"
        self._load_state()
        self._refresh_model_registry()
        self._provenance_service = self._build_provenance_service()
        self._architecture_model = self._build_runtime_architecture_model()
        self._foundation_architecture = self._build_foundation_architecture()
        self._event_bus.subscribe(self._observe_runtime_event)
        self._bridge_module_event_bus()
        self._event_bus.emit(
            "boot.sequence",
            "NiblitUnifiedRuntime",
            {"state_file": str(self._state_file), "runtime_id": self.runtime_id, "trace_id": f"{self.runtime_id}:boot"},
        )

    def _load_state(self) -> None:
        try:
            if self._state_file.exists():
                raw = json.loads(self._state_file.read_text(encoding="utf-8"))
                self._state = RuntimeState.from_dict(raw)
        except Exception as exc:
            log.debug("Failed loading unified runtime state: %s", exc)

    def _save_state(self) -> None:
        try:
            self._state.last_updated_at = _utc_ts()
            self._state_file.write_text(json.dumps(self._state.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        except Exception as exc:
            log.debug("Failed saving unified runtime state: %s", exc)

    def _build_provenance_service(self) -> Any | None:
        try:
            from niblit_memory import PersistenceManager
            from modules.provenance_service import ProvenanceService

            manager = PersistenceManager(root_dir=str(self._state_file.parent / "runtime"))
            manager.initialize_runtime_assets()
            return ProvenanceService(persistence_manager=manager)
        except Exception as exc:
            log.debug("Failed building provenance service: %s", exc)
            return None

    def _build_runtime_architecture_model(self) -> Any | None:
        try:
            from niblit_memory import PersistenceManager
            from modules.runtime_architecture_model import RuntimeArchitectureModel

            manager = PersistenceManager(root_dir=str(self._state_file.parent / "runtime"))
            manager.initialize_runtime_assets()
            return RuntimeArchitectureModel(persistence_manager=manager)
        except Exception as exc:
            log.debug("Failed building runtime architecture model: %s", exc)
            return None

    def _build_foundation_architecture(self) -> Any | None:
        try:
            from modules.foundation_architecture import FoundationArchitecture

            foundation = FoundationArchitecture(
                runtime_id=self.runtime_id,
                persistence_manager=getattr(self._provenance_service, "_persistence_manager", None),
                architecture_model=self._architecture_model,
            )
            foundation.record_model_selection({"active_provider": self._state.active_provider})
            return foundation
        except Exception as exc:
            log.warning("Foundation architecture unavailable; runtime will degrade gracefully: %s", exc)
            return None

    def _model_search_roots(self) -> list[Path]:
        roots = [
            Path("/models"),
            Path(os.environ.get("NIBLIT_MODELS_DIR", "/models")),
            Path.cwd() / "models",
        ]
        deduped: list[Path] = []
        for root in roots:
            try:
                resolved = root.resolve()
            except Exception:
                resolved = root
            if resolved not in deduped:
                deduped.append(resolved)
        return deduped

    def _refresh_model_registry(self) -> None:
        with self._model_lock:
            models: dict[str, dict[str, Any]] = {}
            for root in self._model_search_roots():
                if not root.exists() or not root.is_dir():
                    continue
                for item in root.iterdir():
                    if not item.is_file():
                        continue
                    if item.suffix.lower() != ".gguf":
                        continue
                    models[item.name] = {
                        "name": item.name,
                        "path": str(item),
                        "compatible": True,
                    }
            self._model_registry = models
            if not self._active_model and models:
                self._active_model = next(iter(models.keys()))

    def switch_active_model(self, model_name: str) -> bool:
        target = str(model_name or "").strip()
        if not target:
            return False
        self._refresh_model_registry()
        with self._model_lock:
            if target not in self._model_registry:
                self._event_bus.emit(
                    "model.switch.failed",
                    "NiblitUnifiedRuntime",
                    {"requested_model": target, "reason": "model_not_registered"},
                )
                return False
            previous = self._active_model
            self._event_bus.emit(
                "model.switch.started",
                "NiblitUnifiedRuntime",
                {"previous_model": previous, "next_model": target},
            )
            self._active_model = target
            self._event_bus.emit(
                "model.switch.completed",
                "NiblitUnifiedRuntime",
                {"previous_model": previous, "active_model": target},
            )
            return True

    def model_manager_status(self) -> dict[str, Any]:
        self._refresh_model_registry()
        with self._model_lock:
            registered_models = sorted(self._model_registry.keys())
            return {
                "all_interactions_routed": True,
                "llama_server_owner": self._llama_lifecycle_owner,
                "registered_models": registered_models,
                "active_model": self._active_model,
                "active_model_state": "ready" if self._active_model else "idle",
                "hot_switch_supported": True,
                "lifecycle_events": ["model.switch.started", "model.switch.completed", "model.switch.failed"],
                "compatibility": {name: meta.get("compatible", False) for name, meta in self._model_registry.items()},
            }

    def _update_from_status(self, *, core: Any, observe_only: bool = False) -> dict[str, Any]:
        with self._lock:
            previous_mode = self._state.runtime_mode
            provider_status = self.provider_runtime.status()
            self._state.active_provider = provider_status.get("active_provider", self._state.active_provider)
            self._state.deployment = self.deployment_runtime.detect()
            self._state.runtime_mode = self._state.deployment.get("runtime_mode", self._state.runtime_mode)
            cognitive_status = self.cognitive_runtime.status()
            self._state.cognitive_episodes = list(cognitive_status.get("episodes", []))
            self._state.cognitive_reflections = list(cognitive_status.get("reflections", []))
            self._state.cognitive_compression = dict(cognitive_status.get("compression", {}))
            self._state.cognitive_datasets = dict(cognitive_status.get("datasets", {}))
            self._state.confidence_summary = dict(cognitive_status.get("confidence_summary", {}))
            self._state.cognition_recovery = self.legacy_cognition_recovery.build_report(
                core=core,
                cognitive_status=cognitive_status,
                event_stats=self._event_bus.stats(),
                state_file=str(self._state_file),
            )
            # A supplied Core flushes queued market knowledge to durable storage.
            # Observation must not trigger that write path.
            self._state.market_intelligence = self.market_cognition.status(core=None if observe_only else core)
            retrieval_status = self.adaptive_retrieval.status()
            if not observe_only:
                self.hypothesis_engine.ingest_snapshot_sources(
                    cognitive_status=cognitive_status,
                    market_status=self._state.market_intelligence,
                    retrieval_status=retrieval_status,
                    reflection_report=(cognitive_status.get("reflections", [])[-1] if cognitive_status.get("reflections") else {}),
                    evaluation_history=[],
                    lean_events=[],
                )
            self._state.hypothesis_intelligence = self.hypothesis_engine.status(core=core)
            self._state.market_knowledge_graph = self._state.hypothesis_intelligence.get("market_knowledge_graph", {})
            self._state.contradiction_dashboard = {
                "unresolved_contradictions": self._state.hypothesis_intelligence.get("unresolved_contradictions", []),
                "status_counts": self._state.hypothesis_intelligence.get("summary", {}).get("status_counts", {}),
                "directed_questions": self._state.hypothesis_intelligence.get("directed_questions", []),
            }
            ms = provider_status.get("manager_status", {})
            loaded_models = [
                str(ms.get("qwen_model", "")),
                str(ms.get("hf_model", "")),
                str(ms.get("anthropic_model", "")),
                str(ms.get("ruflo_model", "")),
            ]
            self._state.loaded_models = [m for m in loaded_models if m and m != "n/a"]
            registry = getattr(core, "command_registry", None) if core is not None else None
            if registry is not None and hasattr(registry, "capability_snapshot"):
                capability_context = {"surface": "runtime"}
                if hasattr(core, "_command_registry_snapshot"):
                    capability_context.update(core._command_registry_snapshot())  # pylint: disable=protected-access
                capabilities = registry.capability_snapshot(
                    context=capability_context,
                    surface="runtime",
                    include_unavailable=True,
                    # Telemetry is an observation, not a capability lifecycle
                    # action. Cold discovery otherwise synchronously persists
                    # hundreds of events while holding the runtime lock.
                    emit_events=False,
                )
                self._state.capabilities = capabilities
                self._state.capability_summary = {
                    "total": len(capabilities),
                    "available": sum(1 for item in capabilities if item.get("available")),
                    "unavailable": sum(1 for item in capabilities if not item.get("available")),
                    "categories": sorted({str(item.get("category", "misc")) for item in capabilities}),
                }
            telemetry = self.telemetry_runtime.snapshot(
                core=core,
                state=self._state,
                provider_status=provider_status,
                event_stats=self._event_bus.stats(),
                cognitive_status=cognitive_status,
            )
            telemetry["adaptive_retrieval"] = retrieval_status
            telemetry["market_intelligence"] = {
                "experience_count": self._state.market_intelligence.get("experience_count", 0),
                "dqi_scores": self._state.market_intelligence.get("dqi_scores", [])[-5:],
                "risk_intelligence": self._state.market_intelligence.get("risk_intelligence", [])[-5:],
            }
            telemetry["hypothesis_intelligence"] = {
                "hypothesis_count": self._state.hypothesis_intelligence.get("summary", {}).get("hypothesis_count", 0),
                "unresolved_contradictions": self._state.hypothesis_intelligence.get("summary", {}).get(
                    "unresolved_contradiction_count", 0
                ),
            }
            local_brain_status = {}
            try:
                from modules.local_brain import get_local_brain

                local_brain = get_local_brain()
                if hasattr(local_brain, "status"):
                    local_brain_status = dict(local_brain.status() or {})
                else:
                    local_brain_status = {"model_name": getattr(local_brain, "model_name", "")}
            except Exception:
                local_brain_status = {}
            foundation_status = {}
            if self._foundation_architecture is not None:
                if not observe_only:
                    self._foundation_architecture.record_model_selection(
                        {
                            "active_provider": provider_status.get("active_provider"),
                            "provider_rankings": provider_status.get("manager_status", {}).get("provider_rankings", {}),
                        }
                    )
                foundation_status = self._foundation_architecture.status(
                    provider_status=provider_status,
                    event_stats=self._event_bus.stats(),
                    cognitive_status=cognitive_status,
                    market_status=self._state.market_intelligence,
                    runtime_health={"runtime_state": self._state.runtime_mode},
                    local_brain_status=local_brain_status,
                    architecture_status=self._architecture_model.status() if self._architecture_model is not None else {},
                )
            self._state.foundation_status = dict(foundation_status)
            self._state.runtime_dialogue = list(foundation_status.get("runtime_dialogue", []))
            self._state.understanding_layer = dict(foundation_status.get("understanding_layer", {}))
            self._state.memory_layers = dict(foundation_status.get("memory_layers", {}))
            model_manager_state = self.model_manager_status()
            if foundation_status.get("model_manager"):
                merged_model_manager = dict(foundation_status.get("model_manager", {}))
                merged_model_manager.update(model_manager_state)
            else:
                merged_model_manager = model_manager_state
            _apply_provider_model_identity(
                self._state, provider_status, merged_model_manager,
            )
            self._state.governance = dict(foundation_status.get("governance", {}))
            # active_provider is the provider identity (qwen/hf/etc.). The
            # model manager's active_model is a separate local model selection
            # and must never overwrite that provider field.
            self._state.loaded_models = list(model_manager_state.get("registered_models", self._state.loaded_models))
            if not observe_only:
                self._state.telemetry_snapshots.append(dict(telemetry))
            if len(self._state.telemetry_snapshots) > MAX_TELEMETRY_HISTORY:
                self._state.telemetry_snapshots = self._state.telemetry_snapshots[-MAX_TELEMETRY_HISTORY:]
            if not observe_only and previous_mode != self._state.runtime_mode:
                self._event_bus.emit(
                    "runtime.mode.changed",
                    "NiblitUnifiedRuntime",
                    {"previous_mode": previous_mode, "runtime_mode": self._state.runtime_mode},
                )
            if not observe_only:
                self._event_bus.emit("telemetry.update", "RuntimeTelemetryManager", telemetry)
                self._save_state()
            cognition_payload = dict(cognitive_status)
            cognition_payload["adaptive_retrieval"] = retrieval_status
            cognition_payload["market_intelligence"] = dict(self._state.market_intelligence)
            cognition_payload["hypothesis_intelligence"] = dict(self._state.hypothesis_intelligence)
            return {
                "state": self._state.to_dict(),
                "providers": provider_status,
                "telemetry": telemetry,
                "events": self._event_bus.stats(),
                "cognition": cognition_payload,
                "legacy_cognition": dict(self._state.cognition_recovery),
                "foundation": dict(foundation_status),
            }

    def boot(self, core: Any | None = None) -> dict[str, Any]:
        out = self._update_from_status(core=core)
        self._event_bus.emit(
            "runtime.ready",
            "NiblitUnifiedRuntime",
            {
                "active_provider": out["state"]["active_provider"],
                "runtime_id": self.runtime_id,
                "trace_id": f"{self.runtime_id}:ready",
                "runtime_mode": out["state"]["runtime_mode"],
            },
        )
        return out

    def run_cognitive_cycle(
        self,
        text: str,
        *,
        source: str = "api",
        core: Any | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            from modules.cognitive_ingress import CognitiveIngress
            from niblit_memory import PersistenceManager
            from niblit_memory.unified_memory_engine import get_unified_memory

            persistence = PersistenceManager(root_dir=str(self._state_file.parent / "runtime"))
            persistence.initialize_runtime_assets()
            ingress = CognitiveIngress(
                persistence_manager=persistence,
                knowledge_db=getattr(core, "db", None) if core is not None else None,
                unified_memory=get_unified_memory(),
                provenance_service=self._provenance_service,
                architecture_model=self._architecture_model,
            )
            execution = ingress.ingest(text, source=source, metadata=dict(metadata or {}))
            payload = execution.to_dict()
            payload["runtime_mode"] = self._state.runtime_mode
            self._event_bus.emit("cognitive.execution.completed", "NiblitUnifiedRuntime", payload)
            return payload
        except Exception as exc:
            log.debug("run_cognitive_cycle failed: %s", exc)
            return {"error": str(exc), "response": ""}

    def _observe_runtime_event(self, event: RuntimeEvent) -> None:
        try:
            event_dict = event.to_dict()
            payload = dict(event_dict.get("payload", {}) or {})
            payload.setdefault("runtime_id", self.runtime_id)
            if not payload.get("trace_id"):
                payload["trace_id"] = f"{self.runtime_id}:{event.type}:{event.id}"
            payload.setdefault("runtime_mode", self._state.runtime_mode)
            event_dict["payload"] = payload
            # Prevent feedback amplification: HypothesisEngine emits hypothesis.*
            # events onto the same bus during observe_runtime_event. Without this
            # guard every non-hypothesis event generates O(N) synchronous nested
            # handler calls through cognitive_runtime and market_cognition, causing
            # O(N²) total work during boot's ingest_snapshot_sources phase.
            is_hypothesis_feedback = event.type.startswith("hypothesis.") or event.source == "HypothesisEngine"
            episode = None
            if not is_hypothesis_feedback:
                episode = self.cognitive_runtime.observe_event(event_dict, runtime_mode=self._state.runtime_mode)
                self.market_cognition.observe_event(
                    event.type,
                    event.source,
                    payload,
                    significance=event.significance,
                )
                self.hypothesis_engine.observe_runtime_event(event.type, event.source, payload)
            if episode:
                with self._lock:
                    self._state.cognitive_sessions.append(
                        {
                            "episode_id": episode.get("episode_id"),
                            "topic": episode.get("topic"),
                            "confidence_score": episode.get("confidence_score"),
                            "timestamp": episode.get("timestamp_lineage", {}).get("closed_at"),
                        }
                    )
                    self._state.cognitive_sessions = self._state.cognitive_sessions[-60:]
            if self._foundation_architecture is not None:
                self._foundation_architecture.observe_event(event_dict)
            self._record_canonical_event(event_dict)
            self._run_post_execution_feedback(event_dict, episode=episode)
        except Exception as exc:
            log.debug("Failed observing runtime event: %s", exc)

    def _record_canonical_event(self, event_dict: dict[str, Any]) -> None:
        payload = dict(event_dict.get("payload", {}) or {})
        envelope = normalize_event_envelope(
            event_type=str(event_dict.get("type", "runtime.event")),
            source=str(event_dict.get("source", "runtime")),
            payload=payload,
            runtime_id=self.runtime_id,
            cognition_id=str(payload.get("cognition_id", "")),
            trace_id=str(payload.get("trace_id", "")),
            event_priority=str(payload.get("event_priority", "normal")),
        )
        if self._provenance_service is not None and hasattr(self._provenance_service, "update"):
            try:
                self._provenance_service.update(
                    envelope.trace_id,
                    request_id=str(envelope.payload.get("request_id", envelope.trace_id)),
                    executed_function=str(event_dict.get("type", "runtime.event")),
                    output_summary=str(payload.get("summary") or payload.get("response") or event_dict.get("type", "")),
                    downstream_consumers=["unified_runtime"],
                )
            except Exception:
                pass
        if self._architecture_model is not None and hasattr(self._architecture_model, "observe_event"):
            self._architecture_model.observe_event(
                {"type": envelope.event_type, "source": envelope.source, "payload": envelope.payload},
                lineage_channel="unified_runtime",
            )

    def _run_post_execution_feedback(self, event_dict: dict[str, Any], *, episode: dict[str, Any] | None = None) -> None:
        event_type = str(event_dict.get("type", ""))
        payload = dict(event_dict.get("payload", {}) or {})
        if not is_significant_cognitive_event(event_type, payload):
            return
        market_execution = _is_market_execution(event_type, payload)
        observation = CognitiveObservationRecord(
            request_id=str(payload.get("request_id") or payload.get("trace_id") or ""),
            trace_id=str(payload.get("trace_id", "")),
            event_type=event_type,
            summary=str(payload.get("response") or payload.get("reflection_summary") or payload.get("summary") or event_type)[:280],
            quality_score=float(payload.get("quality_score", payload.get("evaluation_score", 0.5)) or 0.5),
            tool_success=None if not payload.get("tools_called") else True,
            outputs={
                "episode_id": (episode or {}).get("episode_id", ""),
                "tools_called": list(payload.get("tools_called", []) or []),
            },
        )
        try:
            from modules.reflection_engine import get_reflection_engine

            reflection_engine = get_reflection_engine()
            reflection_engine.record_turn(
                quality=observation.quality_score,
                mode=str(payload.get("mode") or payload.get("runtime_mode") or ""),
                intent=str(payload.get("intent") or ""),
                model_used=str(payload.get("provider") or payload.get("active_provider") or ""),
                tool_success=observation.tool_success,
            )
            reflection_report = None
            if event_type.endswith("reflection.complete"):
                reflection = CognitiveReflectionRecord(
                    request_id=observation.request_id,
                    trace_id=observation.trace_id,
                    summary=str(payload.get("reflection_summary") or payload.get("summary") or observation.summary),
                    adaptation_proposals=list(payload.get("adaptation_proposals", []) or []),
                    governance_notes=list(payload.get("governance_notes", []) or []),
                    overall_health=float(payload.get("health", payload.get("overall_health", observation.quality_score)) or observation.quality_score),
                )
                self._remember_feedback(
                    observation, reflection=reflection, market_execution=market_execution,
                )
                return
            if reflection_engine.should_reflect():
                reflection_report = reflection_engine.reflect()
            if reflection_report is not None:
                reflection = CognitiveReflectionRecord(
                    request_id=observation.request_id,
                    trace_id=observation.trace_id,
                    summary=reflection_report.summary,
                    adaptation_proposals=list(reflection_report.adaptation_proposals),
                    governance_notes=list(reflection_report.governance_notes),
                    overall_health=float(reflection_report.overall_health),
                )
                payload["reflection_summary"] = reflection.summary
                self._remember_feedback(
                    observation, reflection=reflection, market_execution=market_execution,
                )
                return
        except Exception as exc:
            log.debug("post-execution reflection failed: %s", exc)
        self._remember_feedback(observation, reflection=None, market_execution=market_execution)

    def _remember_feedback(
        self,
        observation: CognitiveObservationRecord,
        *,
        reflection: CognitiveReflectionRecord | None,
        market_execution: bool,
    ) -> None:
        if market_execution:
            return
        try:
            from niblit_memory.unified_memory_engine import get_unified_memory

            memory = get_unified_memory()
            memory.record_episode(
                {
                    "input": observation.summary,
                    "response": observation.summary,
                    "quality": observation.quality_score,
                    "intent": observation.event_type,
                    "mode": "runtime_feedback",
                }
            )
            memory.remember_contract(
                CognitiveKnowledgeRecord(
                    request_id=observation.request_id,
                    trace_id=observation.trace_id,
                    category="observation",
                    content=observation.summary,
                    importance=max(0.3, min(1.0, observation.quality_score)),
                    tags=[observation.event_type],
                    provenance={"stage": "observation"},
                )
            )
            if reflection is not None:
                memory.remember_contract(
                    CognitiveKnowledgeRecord(
                        request_id=reflection.request_id,
                        trace_id=reflection.trace_id,
                        category="reflection",
                        content=reflection.summary,
                        importance=max(0.3, min(1.0, reflection.overall_health)),
                        tags=["reflection", "feedback"],
                        provenance={"stage": "reflection"},
                    )
                )
        except Exception as exc:
            log.debug("remember_feedback failed: %s", exc)

    def _bridge_module_event_bus(self) -> None:
        if self._module_bus_bridge_installed:
            return
        try:
            from modules.event_bus import EVENT_MARKET_REGIME_FORECAST, get_event_bus

            def _bridge_module_event(event: Any, *, lineage: str | None = None) -> None:
                payload = dict(getattr(event, "payload", {}) or {})
                if payload.get("_runtime_unified_seen"):
                    return
                payload["_runtime_unified_seen"] = True
                payload.setdefault("runtime_id", self.runtime_id)
                payload.setdefault("runtime_mode", self._state.runtime_mode)
                payload.setdefault(
                    "trace_id",
                    payload.get("trace_id") or f"{self.runtime_id}:{getattr(event, 'type', 'event')}:{int(time.time() * 1000)}",
                )
                payload.setdefault("source_repository", payload.get("source_repository") or "niblit")
                payload.setdefault("correlation_id", payload.get("correlation_id") or payload.get("trace_id"))
                if lineage:
                    payload.setdefault("lineage_channel", lineage)
                else:
                    payload.setdefault("lineage_channel", "module_event_bus.bridge")
                self._event_bus.emit(str(getattr(event, "type", "event")), str(getattr(event, "source", "modules")), payload)

            def _handle(event: Any) -> None:
                if str(getattr(event, "type", "")) == EVENT_MARKET_REGIME_FORECAST:
                    return
                _bridge_module_event(event)

            def _handle_market_forecast(event: Any) -> None:
                _bridge_module_event(event, lineage="explicit.market_regime_forecast")

            bus = get_event_bus()
            bus.subscribe_all(_handle)
            bus.subscribe(EVENT_MARKET_REGIME_FORECAST, _handle_market_forecast)
            self._module_bus_bridge_installed = True
        except Exception as exc:
            log.debug("Failed installing module event bus bridge: %s", exc)

    def dispatch_command(self, *, command: str, core: Any | None) -> str:
        with self._lock:
            lower = command.strip().lower()
            if lower.startswith("runtime model switch "):
                target = command.strip()[len("runtime model switch ") :].strip()
                ok = self.switch_active_model(target)
                self._save_state()
                if ok:
                    return json.dumps({"ok": True, "active_model": target}, indent=2, sort_keys=True)
                return json.dumps({"ok": False, "error": "model_not_registered", "requested_model": target}, indent=2, sort_keys=True)
            if lower in {"runtime model status", "runtime models", "runtime model manager"}:
                self._save_state()
                return json.dumps(self.model_manager_status(), indent=2, sort_keys=True)
            if lower in {"runtime cognition recovery", "runtime cognition map", "runtime legacy cognition"}:
                status = self._update_from_status(core=core)
                return json.dumps(status.get("legacy_cognition", {}), indent=2, sort_keys=True)
            if lower in {"runtime causality", "runtime causality status"}:
                status = self._update_from_status(core=core)
                return json.dumps(status.get("cognition", {}).get("causality", {}), indent=2, sort_keys=True)
            rendered_hypothesis = self.hypothesis_engine.render_command(command, core=core)
            if rendered_hypothesis:
                self._save_state()
                return rendered_hypothesis
            rendered_market = self.market_cognition.render_command(command, core=core)
            if rendered_market:
                self._save_state()
                return rendered_market
            out = self.command_runtime.dispatch(command=command, core=core, state=self._state)
            self._save_state()
            return out

    def state(self, *, core: Any | None = None) -> dict[str, Any]:
        return self._update_from_status(core=core, observe_only=True)

    def events(self, *, since: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        return self._event_bus.events(since=since, limit=limit)

    def episodes(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.cognitive_runtime.episodes(limit=limit)

    def reflections(self) -> list[dict[str, Any]]:
        return self.cognitive_runtime.status().get("reflections", [])

    def ingest_external_event(self, *, event_type: str, source: str, payload: dict[str, Any] | None = None) -> None:
        enriched = dict(payload or {})
        enriched.setdefault("runtime_id", self.runtime_id)
        enriched.setdefault("runtime_mode", self._state.runtime_mode)
        enriched.setdefault("source_repository", enriched.get("source_repository") or "niblit")
        enriched.setdefault(
            "trace_id",
            str(enriched.get("trace_id") or f"{self.runtime_id}:{event_type}:{int(time.time() * 1000)}"),
        )
        enriched.setdefault("correlation_id", enriched.get("correlation_id") or enriched.get("trace_id"))
        enriched.setdefault("lineage_channel", enriched.get("lineage_channel") or "unified_runtime.external_ingress")
        envelope = normalize_event_envelope(
            event_type=event_type,
            source=source,
            payload=enriched,
            runtime_id=self.runtime_id,
            cognition_id=str(enriched.get("cognition_id", "")),
            trace_id=str(enriched.get("trace_id")),
            event_priority=str(enriched.get("event_priority", "normal")),
        )
        self._event_bus.emit(event_type, source, envelope.payload)

    def stream_frame(self, *, core: Any | None = None, since: int = 0) -> dict[str, Any]:
        status = self._update_from_status(core=core, observe_only=True)
        # The telemetry ring buffer is internal observation history, not stream
        # data. Serialising it made every 1 Hz frame multiple megabytes, which
        # clients dropped, so the live runtime socket never stayed open.
        streamed_state = {
            key: value for key, value in status["state"].items()
            if key != "telemetry_snapshots"
        }
        return {
            "stream_format": "niblit.runtime.stream.v1",
            "type": "runtime.frame",
            "timestamp": _iso_now(),
            "state": streamed_state,
            "telemetry": status["telemetry"],
            "events": self._event_bus.events(since=since, limit=200),
            "provider": status["providers"],
            "episodes": status["cognition"].get("episodes", []),
            "reflections": status["cognition"].get("reflections", []),
            "dataset": status["cognition"].get("datasets", {}),
            "compression": status["cognition"].get("compression", {}),
            "confidence": status["cognition"].get("confidence_summary", {}),
            "causality": status["cognition"].get("causality", {}),
            "market_intelligence": status["state"].get("market_intelligence", {}),
            "legacy_cognition": status.get("legacy_cognition", {}),
            "capabilities": status["state"].get("capabilities", []),
            "capability_summary": status["state"].get("capability_summary", {}),
            "foundation": status.get("foundation", {}),
            "runtime_dialogue": status["state"].get("runtime_dialogue", []),
            "understanding_layer": status["state"].get("understanding_layer", {}),
            "memory_layers": status["state"].get("memory_layers", {}),
            "model_manager": status["state"].get("model_manager", {}),
            "governance": status["state"].get("governance", {}),
        }


_unified_runtime: NiblitUnifiedRuntime | None = None
_unified_runtime_lock = threading.Lock()


def get_unified_runtime() -> NiblitUnifiedRuntime:
    global _unified_runtime  # pylint: disable=global-statement
    if _unified_runtime is None:
        with _unified_runtime_lock:
            if _unified_runtime is None:
                _unified_runtime = NiblitUnifiedRuntime()
    return _unified_runtime
