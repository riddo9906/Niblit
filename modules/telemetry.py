"""Core telemetry: one process-level provider and W3C trace propagation.

Core is the orchestrator, so a decision that spans Lean and Cloud is only
reconstructable if Core emits the parent span and propagates its context
outward. This module owns that:

* **One provider per process.** ``configure()`` is idempotent; repeated calls
  return the same provider. Instrumentation modules ask for ``span()`` and never
  build their own SDK objects.
* **Disabled is the default and is safe.** With no endpoint the module returns
  no-op spans and empty headers, so imports and tests never require an
  exporter. It does not pretend to be tracing: ``telemetry_status()`` says
  exactly which state it is in.
* **Export is opt-in via standard OTel environment variables** —
  ``OTEL_EXPORTER_OTLP_ENDPOINT`` / ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` —
  so the same configuration works for any collector.
* **Propagation is W3C Trace Context.** ``inject()`` writes ``traceparent`` (and
  ``tracestate`` when present) into outbound headers for Lean and Cloud, both of
  which are HTTP services that accept it.

No secrets, prompts or account identifiers are put into span attributes by this
module; callers add only ids and outcomes.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger(__name__)

SERVICE_NAME = "niblit.core"
TRACER_NAME = "niblit.core.trading"

_lock = threading.Lock()
_provider: Any | None = None
_tracer: Any | None = None
_state = "uninitialised"
_detail = ""


def _endpoint() -> str:
    for name in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def _traces_endpoint() -> str:
    """OTLP/HTTP signal URL. The SDK is given the fully-qualified traces path."""
    endpoint = _endpoint()
    if not endpoint:
        return ""
    path = endpoint.rstrip("/")
    if path.endswith("/v1/traces") or path.endswith("/v1/traces/"):
        return path
    return path + "/v1/traces"


def capture_path() -> str:
    """Optional local span capture file (``NIBLIT_TRACE_JSONL``).

    A collector is not always running, and an unverifiable trace is not
    evidence. This exporter writes one JSON span per line so a cross-process
    trace can be proved locally and read back by the Desktop inspector.
    """
    return (os.getenv("NIBLIT_TRACE_JSONL") or "").strip()


DEFAULT_JSONL_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_JSONL_BACKUPS = 2


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def jsonl_max_bytes() -> int:
    """Size at which the active span capture file rotates (default 64 MB)."""
    return _env_int("NIBLIT_TRACE_JSONL_MAX_BYTES", DEFAULT_JSONL_MAX_BYTES)


def jsonl_backups() -> int:
    """Number of rotated span capture files to keep (default 2)."""
    return _env_int("NIBLIT_TRACE_JSONL_BACKUPS", DEFAULT_JSONL_BACKUPS)


class JsonlSpanExporter:
    """Append-only newline-delimited JSON span exporter with size rotation.

    When the active file reaches ``max_bytes``, it is renamed to ``.1`` and a
    fresh active file is started. Older backups shift upward; the oldest backup
    is removed only when a new rotation needs the slot, and that removal is
    logged so it is not silent. No spans are truncated in place.
    """

    def __init__(self, path: str, *, max_bytes: int | None = None,
                 backups: int | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max(1, int(max_bytes)) if max_bytes is not None else jsonl_max_bytes()
        self.backups = max(1, int(backups)) if backups is not None else jsonl_backups()
        self._lock = threading.Lock()

    def _backup_path(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def _rotate(self) -> None:
        oldest = self._backup_path(self.backups)
        if oldest.exists():
            try:
                oldest.unlink()
                logger.info("Span capture backup rotated out: %s", oldest)
            except OSError as exc:
                logger.warning("Could not remove old span backup %s: %s", oldest, exc)
                return
        for index in range(self.backups - 1, 0, -1):
            source = self._backup_path(index)
            if source.exists():
                os.replace(source, self._backup_path(index + 1))
        if self.path.exists():
            os.replace(self.path, self._backup_path(1))
        logger.info("Rotated span capture %s at %d bytes", self.path, self.max_bytes)

    def _maybe_rotate(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                self._rotate()
        except OSError as exc:
            logger.warning("Span capture rotation check failed: %s", exc)

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            with self._lock:
                self._maybe_rotate()
                with open(self.path, "a", encoding="utf-8") as handle:
                    for span in spans:
                        handle.write(json.dumps(json.loads(span.to_json()),
                                                sort_keys=True) + "\n")
        except Exception as exc:  # a capture failure must not break a request
            logger.warning("Span capture failed: %s", exc)
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def configure(*, service_version: str = "r18") -> Any | None:
    """Create (once) the process tracer provider. Returns it, or ``None``."""
    global _provider, _tracer, _state, _detail
    with _lock:
        if _state != "uninitialised":
            return _provider
        endpoint = _endpoint()
        capture = capture_path()
        if not endpoint and not capture:
            _state = "disabled"
            _detail = "neither OTLP endpoint nor NIBLIT_TRACE_JSONL configured"
            return None
        try:
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError as exc:
            _state = "unavailable"
            _detail = f"opentelemetry sdk missing: {exc}"
            logger.info("Core telemetry disabled: %s", _detail)
            return None

        resource = Resource.create(
            {
                "service.name": os.getenv("OTEL_SERVICE_NAME", SERVICE_NAME),
                "service.version": service_version,
                "service.namespace": "niblit",
                "niblit.pillar": "core",
                "deployment.environment": os.getenv("NIBLIT_ENVIRONMENT", "desktop"),
            }
        )
        provider = TracerProvider(resource=resource)
        exporters: list[str] = []
        if endpoint:
            protocol = (os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL") or "http/protobuf").strip()
            try:
                if protocol in ("grpc",):
                    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
                else:
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                provider.add_span_processor(
                    BatchSpanProcessor(OTLPSpanExporter(endpoint=_traces_endpoint()))
                )
                exporters.append(f"otlp:{endpoint}")
            except ImportError as exc:
                _detail = f"OTLP exporter missing: {exc}"
                logger.warning("Core OTLP export disabled: %s", _detail)
            except Exception as exc:  # malformed endpoint etc. — do not crash Core
                _detail = f"exporter configuration failed: {type(exc).__name__}"
                logger.warning("Core OTLP export disabled: %s", _detail)
        if capture:
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor

            provider.add_span_processor(SimpleSpanProcessor(JsonlSpanExporter(capture)))
            exporters.append(f"jsonl:{capture}")
        if not exporters:
            _state = "unavailable"
            _detail = _detail or "no span exporter could be configured"
            return None

        trace.set_tracer_provider(provider)
        _provider = provider
        _tracer = trace.get_tracer(TRACER_NAME)
        _state = "ready"
        _detail = "exporting to " + ", ".join(exporters)
        logger.info("Core telemetry ready: %s", _detail)
        return provider


def tracer() -> Any | None:
    if _state == "uninitialised":
        configure()
    return _tracer


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """Start a span, or yield a no-op object when tracing is disabled."""
    current = tracer()
    if current is None:
        yield _NoOpSpan()
        return
    with current.start_as_current_span(name) as active:
        for key, value in attributes.items():
            if value is None:
                continue
            try:
                active.set_attribute(key, value)
            except Exception:  # a bad attribute must not break a decision
                pass
        try:
            yield active
        except Exception as exc:
            try:
                active.record_exception(exc)
                active.set_attribute("niblit.error_class", type(exc).__name__)
            except Exception:
                pass
            raise


class _NoOpSpan:
    def set_attribute(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_exception(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def get_span_context(self) -> Any:
        return None


def inject(headers: dict[str, str]) -> dict[str, str]:
    """Add W3C trace context to outbound headers. Empty when disabled."""
    if tracer() is None:
        return headers
    try:
        from opentelemetry.propagate import inject as otel_inject

        otel_inject(headers)
    except Exception:
        pass
    return headers


@contextmanager
def use_remote_context(headers: Any) -> Iterator[None]:
    """Attach inbound W3C trace context for the duration of a request.

    Extraction is independent of span creation: a downstream service can
    continue the caller's trace even when this process has no local exporter.
    Only the standard traceparent/tracestate carrier fields are accepted.
    """
    try:
        from opentelemetry.context import attach, detach
        from opentelemetry.propagate import extract

        carrier = {}
        for key, value in headers.items():
            name = str(key).lower()
            if name in {"traceparent", "tracestate"}:
                carrier[name] = str(value)
        token = attach(extract(carrier))
    except Exception:
        yield
        return
    try:
        yield
    finally:
        detach(token)


def current_trace_id() -> str | None:
    """Hex trace id of the active span, or ``None`` when not tracing."""
    if tracer() is None:
        return None
    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if context is not None and context.is_valid:
            return format(context.trace_id, "032x")
    except Exception:
        return None
    return None


def extract(headers: Any) -> Any:
    """Extract a remote context from inbound headers (``None`` when disabled)."""
    if tracer() is None:
        return None
    try:
        from opentelemetry.propagate import extract as otel_extract

        incoming = {str(k).lower(): v for k, v in dict(headers or {}).items()}
        return otel_extract(incoming)
    except Exception:
        return None


def force_flush(timeout_millis: int = 5000) -> bool:
    if _provider is None:
        return False
    try:
        return bool(_provider.force_flush(timeout_millis))
    except Exception:
        return False


def shutdown() -> None:
    if _provider is None:
        return
    try:
        _provider.shutdown()
    except Exception:
        pass


def telemetry_status() -> dict[str, Any]:
    return {
        "tracer": TRACER_NAME,
        "state": _state,
        "detail": _detail,
        "endpoint": _endpoint(),
        "capture": capture_path(),
        "provider_configured": _provider is not None,
        "propagation": "w3c-tracecontext",
    }


__all__ = [
    "JsonlSpanExporter",
    "capture_path",
    "configure",
    "current_trace_id",
    "extract",
    "force_flush",
    "inject",
    "shutdown",
    "span",
    "telemetry_status",
    "tracer",
]
