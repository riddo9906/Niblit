"""Read-only HTTP GET transport, small per-provider timeout, bounded body.

No method here can write: there is exactly one verb. The transport is
injectable so tests never touch the network.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

DEFAULT_TIMEOUT = 8.0
MAX_BODY_BYTES = 1_500_000
USER_AGENT = "NiblitKnowledgeBot/1.0 (read-only; contact: local operator)"


def provider_timeout() -> float:
    try:
        return max(1.0, min(float(os.getenv("NIBLIT_KNOWLEDGE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT)), 20.0))
    except ValueError:
        return DEFAULT_TIMEOUT


@dataclass(frozen=True)
class Response:
    status_code: int
    url: str
    body: bytes
    content_type: str = ""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class Transport(Protocol):
    """The one operation an adapter may use on a provider."""

    def get(self, url: str, *, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> Response: ...


class HttpTransport:
    """One GET per call, no redirects, no credentials, bounded response size."""

    def __init__(self, *, timeout: float | None = None, client: Any = None):
        import httpx

        self.timeout = timeout or provider_timeout()
        self._client = client or httpx.Client(
            timeout=self.timeout, follow_redirects=False, trust_env=False,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
        )

    def get(self, url: str, *, params: Mapping[str, Any] | None = None,
            headers: Mapping[str, str] | None = None) -> Response:
        if not str(url).startswith(("http://", "https://")):
            raise ValueError("only absolute HTTP(S) URLs are allowed")
        if any(secret in url.lower() for secret in ("token=", "api_key=", "apikey=", "key=")):
            raise ValueError("provider URL carries a credential-like parameter")
        with self._client.stream("GET", url, params=dict(params or {}),
                                 headers=dict(headers or {})) as response:
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    raise ValueError("provider response exceeds the bounded size")
                chunks.append(chunk)
            return Response(status_code=response.status_code, url=str(response.url),
                            body=b"".join(chunks),
                            content_type=str(response.headers.get("content-type", "")))

    def close(self):
        self._client.close()


__all__ = ["DEFAULT_TIMEOUT", "MAX_BODY_BYTES", "Response", "Transport", "HttpTransport",
           "provider_timeout"]
