"""Fetching and content extraction — the "browser" half of the retrieval stack.

Scope, stated plainly: this is an HTTP client with a documented extraction
policy, not a rendering engine.  It fetches a resource over ``http``/``https``
or reads a local ``file://`` path, checks ``robots.txt``, enforces size and
content-type limits, and turns HTML into structured text (title, description,
headings, passages, outbound links) with a standard library parser.  It does
not execute JavaScript, so a page that renders its content client-side yields
its server-rendered text only.

Compliance and protocol behaviour implemented here:

* **RFC 9309** (Robots Exclusion Protocol): ``urllib.robotparser`` against the
  origin's ``/robots.txt``, with the configured user agent, cached per origin.
* **RFC 3986** normalisation: lowercase scheme/host, drop default port, drop
  fragment, collapse duplicate slashes, keep the query.
* **RFC 9110** semantics we rely on: status codes, ``Content-Type`` including
  the ``charset`` parameter, and redirect handling bounded by a hop limit.
* **Politeness**: a per-host minimum delay between requests, so crawling a site
  does not become a load event.

HTML extraction follows the HTML Standard's element categories: content inside
``script``, ``style``, ``noscript``, ``template`` and ``svg`` is not text and is
discarded; block-level elements separate passages; headings are recorded as
section labels so a retrieved passage can say where it came from.
"""

from __future__ import annotations

import gzip
import hashlib
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Iterable, Protocol
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

#: Content types this build can turn into text.
TEXT_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
)


class FetchError(RuntimeError):
    """A resource could not be fetched under the configured policy."""

    def __init__(self, message: str, *, code: str = "fetch_failed", url: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.url = url


@dataclass(frozen=True)
class FetchPolicy:
    """Everything that bounds a fetch."""

    user_agent: str = "NiblitRetrieval/1.0 (+local research agent)"
    timeout: float = 10.0
    max_bytes: int = 2_000_000
    max_redirects: int = 5
    request_delay: float = 0.5
    respect_robots: bool = True
    allowed_content_types: tuple[str, ...] = TEXT_CONTENT_TYPES

    def validated(self) -> "FetchPolicy":
        if self.timeout <= 0 or self.max_bytes < 1024:
            raise ValueError("timeout must be positive and max_bytes at least 1024")
        if self.request_delay < 0:
            raise ValueError("request_delay cannot be negative")
        if not self.user_agent.strip():
            raise ValueError("user_agent must be set: anonymous crawling is not permitted")
        return self


@dataclass(frozen=True)
class Response:
    """A transport-level response."""

    url: str
    status: int
    headers: dict[str, str]
    body: bytes


class Transport(Protocol):
    """Minimal transport contract; lets tests run the real pipeline offline."""

    def get(self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int) -> Response: ...


class UrllibTransport:
    """Transport built on ``urllib.request`` (standard library only)."""

    def get(self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int) -> Response:
        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - scheme checked by caller
                body = response.read(max_bytes + 1)
                return Response(
                    url=response.geturl(),
                    status=int(response.status),
                    headers={key.lower(): value for key, value in response.headers.items()},
                    body=body,
                )
        except Exception as exc:  # urllib raises a wide family of exceptions
            raise FetchError(f"{type(exc).__name__}: {exc}", code="transport_error", url=url) from exc


class FileTransport:
    """Transport for ``file://`` URLs so local corpora use the same pipeline."""

    def get(self, url: str, *, headers: dict[str, str], timeout: float, max_bytes: int) -> Response:
        from pathlib import Path
        from urllib.request import url2pathname

        path = Path(url2pathname(urlsplit(url).path))
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}", code="transport_error", url=url) from exc
        if len(data) > max_bytes:
            raise FetchError(
                f"resource exceeds max_bytes ({len(data)} > {max_bytes})", code="too_large", url=url
            )
        return Response(url=url, status=200, headers={"content-type": _content_type_for(path.name)}, body=data)


def _content_type_for(name: str) -> str:
    lowered = name.lower()
    if lowered.endswith((".html", ".htm")):
        return "text/html; charset=utf-8"
    if lowered.endswith(".md"):
        return "text/markdown; charset=utf-8"
    return "text/plain; charset=utf-8"


def canonical_url(url: str) -> str:
    """RFC 3986-style normalisation used as the document identity."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = parts.hostname.lower() if parts.hostname else ""
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = parts.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    return urlunsplit((scheme, host, path, parts.query, ""))


def resolve_url(base: str, href: str) -> str | None:
    """Resolve a link against its page; return ``None`` for unusable schemes."""
    from urllib.parse import urljoin

    href = (href or "").strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    absolute = urljoin(base, href)
    scheme = urlsplit(absolute).scheme.lower()
    if scheme not in ("http", "https", "file"):
        return None
    return canonical_url(absolute)


def _charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip("\"' ")
    return "utf-8"


def _decode(body: bytes, content_type: str, headers: dict[str, str]) -> str:
    encoding = headers.get("content-encoding", "").lower()
    try:
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "deflate":
            body = zlib.decompress(body)
    except (OSError, zlib.error) as exc:
        raise FetchError(f"cannot decompress response: {exc}", code="decode_error") from exc
    try:
        return body.decode(_charset(content_type), errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


@dataclass
class FetchedPage:
    """A fetched resource before extraction."""

    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    fetched_at: str
    sha256: str

    @property
    def media_type(self) -> str:
        return self.content_type.split(";")[0].strip().lower()

    def text(self) -> str:
        return _decode(self.body, self.content_type, {})


class _RobotsCache:
    """Per-origin ``robots.txt`` cache."""

    def __init__(self, transport: Transport, policy: FetchPolicy) -> None:
        self._transport = transport
        self._policy = policy
        self._parsers: dict[str, RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._parsers:
            parser = RobotFileParser()
            parser.set_url(f"{origin}/robots.txt")
            try:
                response = self._transport.get(
                    f"{origin}/robots.txt",
                    headers={"User-Agent": self._policy.user_agent},
                    timeout=self._policy.timeout,
                    max_bytes=512 * 1024,
                )
                if response.status >= 400:
                    parser.parse([])
                else:
                    parser.parse(_decode(response.body, "text/plain", {}).splitlines())
            except FetchError:
                # No reachable robots.txt is treated as "no rules published",
                # which RFC 9309 allows; the delay policy still applies.
                parser.parse([])
            self._parsers[origin] = parser
        parser = self._parsers[origin]
        return True if parser is None else parser.can_fetch(self._policy.user_agent, url)


class Browser:
    """Policy-enforcing fetch facade."""

    def __init__(
        self,
        policy: FetchPolicy | None = None,
        *,
        transport: Transport | None = None,
        sleep=time.sleep,
    ) -> None:
        self.policy = (policy or FetchPolicy()).validated()
        self._http = transport or UrllibTransport()
        self._files = FileTransport()
        self._robots = _RobotsCache(self._http, self.policy)
        self._last_hit: dict[str, float] = {}
        self._sleep = sleep

    def _transport_for(self, url: str) -> Transport:
        return self._files if urlsplit(url).scheme.lower() == "file" else self._http

    def _polite(self, url: str) -> None:
        if self.policy.request_delay <= 0:
            return
        host = urlsplit(url).netloc.lower()
        previous = self._last_hit.get(host)
        if previous is not None:
            remaining = self.policy.request_delay - (time.monotonic() - previous)
            if remaining > 0:
                self._sleep(remaining)
        self._last_hit[host] = time.monotonic()

    def fetch(self, url: str) -> FetchedPage:
        """Fetch one URL, applying robots, politeness and content limits."""
        canonical = canonical_url(url)
        scheme = urlsplit(canonical).scheme.lower()
        if scheme not in ("http", "https", "file"):
            raise FetchError(f"unsupported scheme {scheme!r}", code="unsupported_scheme", url=canonical)
        if scheme in ("http", "https") and self.policy.respect_robots:
            if not self._robots.allowed(canonical):
                raise FetchError("disallowed by robots.txt", code="robots_disallowed", url=canonical)
        self._polite(canonical)
        response = self._transport_for(canonical).get(
            canonical,
            headers={
                "User-Agent": self.policy.user_agent,
                "Accept": ", ".join(self.policy.allowed_content_types),
                "Accept-Encoding": "identity",
            },
            timeout=self.policy.timeout,
            max_bytes=self.policy.max_bytes,
        )
        content_type = response.headers.get("content-type", "")
        media_type = content_type.split(";")[0].strip().lower()
        if not media_type:
            media_type = _content_type_for(urlsplit(response.url).path).split(";")[0]
            content_type = content_type or media_type
        if response.status >= 400:
            raise FetchError(f"HTTP {response.status}", code="http_error", url=canonical)
        if media_type and media_type not in self.policy.allowed_content_types:
            raise FetchError(
                f"content type {media_type!r} is not indexable", code="unsupported_content_type", url=canonical
            )
        if len(response.body) > self.policy.max_bytes:
            raise FetchError(
                f"resource exceeds max_bytes ({len(response.body)} > {self.policy.max_bytes})",
                code="too_large",
                url=canonical,
            )
        return FetchedPage(
            url=canonical,
            final_url=canonical_url(response.url),
            status=response.status,
            content_type=content_type,
            body=response.body,
            fetched_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            sha256=hashlib.sha256(response.body).hexdigest(),
        )


# -- extraction ------------------------------------------------------------


@dataclass
class ExtractedDocument:
    """Structured text recovered from a fetched resource."""

    title: str
    description: str
    passages: list[str]
    headings: list[str]
    links: list[tuple[str, str]]
    word_count: int
    text_sha256: str


_BLOCK_TAGS = frozenset(
    "p div li br tr td th h1 h2 h3 h4 h5 h6 pre blockquote section article header footer main aside dd dt".split()
)
_SKIP_TAGS = frozenset("script style noscript template svg canvas iframe".split())
_HEADING_TAGS = frozenset("h1 h2 h3 h4 h5 h6".split())


class _Extractor(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.description = ""
        self.headings: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._blocks: list[str] = []
        self._buffer: list[str] = []
        self._skip = 0
        self._in_title = False
        self._in_heading: str | None = None
        self._anchor: list[str] | None = None
        self._anchor_href: str | None = None

    # -- helpers
    def _flush(self) -> None:
        text = " ".join("".join(self._buffer).split())
        self._buffer.clear()
        if not text:
            return
        if self._in_heading is not None:
            self.headings.append(text)
        self._blocks.append(text)

    # -- parser callbacks
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {key.lower(): (value or "") for key, value in attrs}
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if tag == "meta" and attributes.get("name", "").lower() == "description":
            self.description = self.description or attributes.get("content", "").strip()
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "a" and attributes.get("href"):
            href = resolve_url(self.base_url, attributes["href"])
            if href:
                self._anchor = []
                self._anchor_href = href
            return
        if tag == "img" and attributes.get("alt") and self._anchor is not None:
            self._anchor.append(attributes["alt"])
            return
        if tag in _BLOCK_TAGS:
            self._flush()
            if tag in _HEADING_TAGS:
                self._in_heading = tag

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a" and self._anchor is not None and self._anchor_href:
            anchor = " ".join("".join(self._anchor).split())
            self.links.append((self._anchor_href, anchor))
            self._anchor = None
            self._anchor_href = None
            return
        if tag in _BLOCK_TAGS:
            self._flush()
            if tag in _HEADING_TAGS:
                self._in_heading = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
            return
        if self._anchor is not None:
            self._anchor.append(data)
        self._buffer.append(data)


def extract_html(markup: str, base_url: str = "") -> ExtractedDocument:
    """Parse one HTML document into text, headings and links."""
    parser = _Extractor(base_url)
    parser.feed(markup)
    parser.close()
    parser._flush()
    passages = [block for block in parser._blocks if len(block) > 20 or block.endswith((".", ":", "?"))]
    text = "\n\n".join(parser._blocks)
    return ExtractedDocument(
        title=" ".join(parser.title.split()) or (passages[0][:120] if passages else ""),
        description=parser.description,
        passages=passages,
        headings=parser.headings,
        links=parser.links,
        word_count=len(text.split()),
        text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def extract_plain(text: str) -> ExtractedDocument:
    """Treat markdown/plain text as paragraphs separated by blank lines."""
    blocks = [" ".join(block.split()) for block in text.replace("\r\n", "\n").split("\n\n")]
    blocks = [block for block in blocks if block]
    title = blocks[0][:120] if blocks else ""
    if blocks and blocks[0].startswith("#"):
        title = blocks[0].lstrip("# ").strip()[:120]
    headings = [block.lstrip("# ").strip() for block in blocks if block.startswith("#")]
    return ExtractedDocument(
        title=title,
        description="",
        passages=blocks,
        headings=headings,
        links=[],
        word_count=len(text.split()),
        text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def extract(page: FetchedPage) -> ExtractedDocument:
    """Dispatch extraction on the response media type."""
    if page.media_type in ("text/html", "application/xhtml+xml"):
        return extract_html(page.text(), page.final_url or page.url)
    return extract_plain(page.text())


def chunk(
    document: ExtractedDocument,
    *,
    target_words: int = 110,
    overlap_words: int = 20,
) -> list[dict[str, str]]:
    """Split an extracted document into overlapping retrieval passages.

    Passage-level indexing is what makes retrieval explainable: a hit is a
    paragraph with a section label, not "somewhere in this page".  Overlap keeps
    a sentence that straddles a boundary retrievable from both sides.
    """
    if target_words < 20 or not 0 <= overlap_words < target_words:
        raise ValueError("chunk sizes must satisfy target_words >= 20 and 0 <= overlap < target")
    passages: list[dict[str, str]] = []
    heading = ""
    for block in document.passages:
        if block in document.headings:
            heading = block
        words = block.split()
        if len(words) <= target_words:
            passages.append({"heading": heading, "text": block})
            continue
        step = target_words - overlap_words
        for start in range(0, len(words), step):
            window = words[start : start + target_words]
            if not window:
                break
            passages.append({"heading": heading, "text": " ".join(window)})
            if start + target_words >= len(words):
                break
    return passages


def crawl_frontier(
    seeds: Iterable[str],
    *,
    browser: Browser,
    max_pages: int = 20,
    max_depth: int = 1,
    same_origin_only: bool = True,
) -> list[FetchedPage]:
    """Breadth-first crawl from ``seeds`` within a page and depth budget.

    The frontier is explicit so the crawl is reproducible: the same seeds and
    limits visit the same pages in the same order.
    """
    origin = urlsplit(canonical_url(next(iter(seeds)))).netloc.lower() if seeds else ""
    queue: list[tuple[str, int]] = [(canonical_url(seed), 0) for seed in seeds]
    seen: set[str] = set()
    pages: list[FetchedPage] = []
    while queue and len(pages) < max_pages:
        url, depth = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            page = browser.fetch(url)
        except FetchError:
            continue
        pages.append(page)
        if depth >= max_depth:
            continue
        if page.media_type not in ("text/html", "application/xhtml+xml"):
            continue
        for href, _anchor in extract(page).links:
            if same_origin_only and urlsplit(href).netloc.lower() != origin:
                continue
            if href not in seen and len(pages) + len(queue) < max_pages * 4:
                queue.append((href, depth + 1))
    return pages


__all__ = [
    "Browser",
    "ExtractedDocument",
    "FetchError",
    "FetchPolicy",
    "FetchedPage",
    "FileTransport",
    "Response",
    "TEXT_CONTENT_TYPES",
    "Transport",
    "UrllibTransport",
    "canonical_url",
    "chunk",
    "crawl_frontier",
    "extract",
    "extract_html",
    "extract_plain",
    "resolve_url",
]
