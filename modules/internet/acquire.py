"""Controlled acquisition and extraction for the Internet Manager.

This module deliberately does not introduce a second network stack. The SSRF
guard used here is `modules.governed_research._url_allowed` and the redirect
handler is `modules.governed_research._PublicRedirects`; both were already
audited for R18/R19. What is added is what research needs and the governed tool
did not expose: raw bytes (for PDF and hashing), an HTTP cache honouring
Cache-Control, a robots.txt decision, MIME verification, and extraction into
addressable passages.

Protocol behaviour follows RFC 9110 (methods, status, redirects), RFC 9111
(cache freshness; only a documented subset: max-age, no-store, Expires) and
RFC 9309 (robots.txt; the most specific matching group, longest match wins —
delegated to `urllib.robotparser`, which implements that matching).

Fetched content is untrusted data. Nothing here interprets it as instructions.
"""

from __future__ import annotations

import hashlib
import re
import socket
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from modules.governed_research import _url_allowed
from modules.internet import transport

USER_AGENT = "NiblitResearch/1.0 (+https://niblit.local/research; contact=operator)"
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_BYTES = 4_000_000
MAX_REDIRECTS = 5

ALLOWED_MIME_PREFIXES = ("text/", "application/xhtml", "application/xml", "application/json",
                         "application/pdf", "application/rss", "application/atom")
ALLOWED_MIME_EXACT = ("application/octet-stream",)

ROBOTS_CACHE_TTL = 3600.0
_robots_cache: dict[str, tuple[float, Any]] = {}
_host_last_request: dict[str, float] = {}
MIN_HOST_INTERVAL = 1.0  # politeness floor between requests to the same host


class AcquisitionError(Exception):
    """A retrieval failed in a classified way; callers persist the class."""

    def __init__(self, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.retryable = retryable


@dataclass
class FetchedResource:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    sha256: str
    fetched_at: float
    from_cache: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    # Security evidence for this retrieval (R21 connection-bound validation).
    connected_address: str = ""
    resolved_addresses: tuple[str, ...] = ()
    connection_binding_verified: bool = False
    security_events: list[dict[str, Any]] = field(default_factory=list)
    redirects: list[str] = field(default_factory=list)
    transport: str = "niblit.internet.transport/1"

    @property
    def size(self) -> int:
        return len(self.body)


def _cache_ttl(headers: Any, default: float = 0.0) -> float:
    """Freshness lifetime from Cache-Control/Expires, per RFC 9111 §4.2 (subset)."""
    cache_control = (headers.get("Cache-Control") or "").lower()
    if "no-store" in cache_control:
        return 0.0
    match = re.search(r"max-age\s*=\s*(\d+)", cache_control)
    if match:
        return float(match.group(1))
    expires = headers.get("Expires")
    if expires:
        try:
            from email.utils import parsedate_to_datetime

            when = parsedate_to_datetime(expires).timestamp()
            return max(0.0, when - time.time())
        except (TypeError, ValueError):
            return default
    return default


def _check_public(url: str) -> None:
    allowed, reason = _url_allowed(url)
    if not allowed:
        raise AcquisitionError("blocked_destination", reason)


def robots_allows(url: str, *, timeout: float = 8.0) -> tuple[bool, str]:
    """RFC 9309 decision for our user agent.

    `urllib.robotparser` is used rather than a hand-written matcher: it already
    implements group selection, Allow/Disallow precedence and longest-match, and
    a hand-rolled version would silently disagree with the RFC on edge cases.
    Robots is a crawl-permission mechanism, not access control, and a failure to
    read robots.txt does not grant permission when the server forbids it.
    """
    import urllib.robotparser

    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    now = time.time()
    cached = _robots_cache.get(origin)
    if cached and now - cached[0] < ROBOTS_CACHE_TTL:
        parser = cached[1]
    else:
        parser = urllib.robotparser.RobotFileParser()
        robots_url = origin + "/robots.txt"
        try:
            resource = fetch_resource(robots_url, timeout=timeout, use_cache=False,
                                      respect_robots=False, max_bytes=512_000)
            parser.parse(resource.body.decode("utf-8", errors="replace").splitlines())
        except AcquisitionError as exc:
            if exc.code in ("http_status", "blocked_destination"):
                # 4xx robots means no restrictions (RFC 9309 §2.3.1.3); 5xx means
                # "disallow all" for a bounded period. `_PublicRedirects`/status
                # details are classified below by the caller-visible code.
                parser.allow_all = exc.code == "http_status" and "40" in exc.detail
                if not parser.allow_all:
                    _robots_cache[origin] = (now, parser)
                    return False, f"robots.txt unavailable ({exc.code})"
            else:
                return False, f"robots.txt unavailable ({exc.code})"
        _robots_cache[origin] = (now, parser)
    allowed = parser.can_fetch(USER_AGENT, url)
    return allowed, "" if allowed else "disallowed by robots.txt"


def fetch_resource(url: str, *, timeout: float = DEFAULT_TIMEOUT,
                   max_bytes: int = DEFAULT_MAX_BYTES, use_cache: bool = True,
                   respect_robots: bool = True, max_redirects: int = MAX_REDIRECTS,
                   resolver=None) -> FetchedResource:
    """Retrieve one public HTTP(S) resource under resource and safety limits."""
    from modules.internet.store import InternetStore

    if resolver is None:
        resolver = socket.getaddrinfo

    _check_public(url)
    if respect_robots:
        allowed, reason = robots_allows(url)
        if not allowed:
            raise AcquisitionError("robots_disallowed", reason)

    cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    store = InternetStore() if use_cache else None
    if store is not None:
        hit = store.cached(cache_key)
        if hit is not None:
            return FetchedResource(url=url, final_url=url, status=hit["status"],
                                   content_type=hit["content_type"] or "",
                                   body=hit["body"], sha256=hit["sha256"],
                                   fetched_at=hit["fetched_at"], from_cache=True)

    host = urllib.parse.urlsplit(url).hostname or ""
    last = _host_last_request.get(host)
    if last is not None:
        wait = MIN_HOST_INTERVAL - (time.time() - last)
        if wait > 0:
            time.sleep(min(wait, MIN_HOST_INTERVAL))
    _host_last_request[host] = time.time()

    started = time.time()
    try:
        # Connection-bound retrieval: each hop's destination is resolved once,
        # validated and pinned, and the socket connects to that literal address.
        fetched = transport.fetch(url, timeout=timeout, max_bytes=max_bytes,
                                  max_redirects=max_redirects, resolver=resolver,
                                  allowed_url=_url_allowed)
    except transport.TransportError as exc:
        code = exc.code if exc.code in ("blocked_destination", "unsupported_scheme",
                                        "malformed_url", "http_status", "network_failure",
                                        "response_too_large", "too_many_redirects",
                                        "invalid_redirect", "unresolvable_destination",
                                        "prohibited_destination") else "network_failure"
        raise AcquisitionError(code, exc.detail,
                               retryable=code in ("network_failure", "http_status")) from exc

    final_url = fetched.final_url
    status = fetched.status
    headers = fetched.headers
    body = fetched.body
    mime = fetched.content_type.split(";")[0].strip().lower() or "application/octet-stream"
    if not _mime_allowed(mime):
        raise AcquisitionError("unsupported_content_type", mime)
    _check_public(final_url)  # the redirect target must satisfy the same policy
    digest_value = hashlib.sha256(body).hexdigest()
    fetched_at = time.time()
    if store is not None:
        ttl = _cache_ttl(_HeaderView(headers))
        if ttl > 0:
            store.cache(cache_key, url=final_url, status=status, content_type=mime,
                        sha256=digest_value, body=body, ttl_seconds=ttl)
    return FetchedResource(url=url, final_url=final_url, status=status, content_type=mime,
                           body=body, sha256=digest_value, fetched_at=fetched_at,
                           headers=headers,
                           connected_address=(fetched.connected_addresses[-1]
                                              if fetched.connected_addresses else ""),
                           resolved_addresses=tuple(
                               item["address"] for item in
                               (fetched.security_events[-1].get("policy_checks") or [])),
                           connection_binding_verified=bool(
                               fetched.security_events[-1].get("connection_binding_verified")),
                           security_events=fetched.security_events,
                           redirects=fetched.redirects)


class _HeaderView:
    """Case-insensitive header access over a plain dict (the response is closed)."""

    def __init__(self, headers: dict[str, str]) -> None:
        self._headers = {key.lower(): value for key, value in headers.items()}

    def get(self, name: str) -> str | None:
        return self._headers.get(name.lower())


def _mime_allowed(mime: str) -> bool:
    if mime in ALLOWED_MIME_EXACT:
        return True
    return any(mime.startswith(prefix) for prefix in ALLOWED_MIME_PREFIXES)


# ── extraction ────────────────────────────────────────────────────────────
PARSER_VERSION = "niblit.internet.extract/1"


@dataclass
class ExtractedDocument:
    mime: str
    parser: str
    parser_version: str
    title: str | None
    language: str | None
    language_method: str
    text: str
    passages: list[dict[str, Any]]
    warnings: list[str]
    structure: dict[str, Any] = field(default_factory=dict)


def extract(resource: FetchedResource, *, max_passages: int = 400) -> ExtractedDocument:
    mime = (resource.content_type or "").split(";")[0].strip().lower()
    if mime == "application/pdf" or resource.final_url.lower().endswith(".pdf"):
        return _extract_pdf(resource, max_passages=max_passages)
    if mime.startswith("text/html") or mime in ("application/xhtml+xml", ""):
        return _extract_html(resource, max_passages=max_passages)
    return _extract_text(resource, max_passages=max_passages)


def _extract_html(resource: FetchedResource, *, max_passages: int) -> ExtractedDocument:
    from lxml import html as lxml_html

    warnings: list[str] = []
    encoding = None
    match = re.search(r"charset=([\w\-]+)", resource.content_type or "", re.I)
    if match:
        encoding = match.group(1)
    try:
        document = lxml_html.fromstring(resource.body, parser=lxml_html.HTMLParser(
            encoding=encoding or "utf-8", recover=True, no_network=True))
    except Exception as exc:  # lxml raises several types on hostile input
        raise AcquisitionError("extraction_failed", f"html parse failed: {type(exc).__name__}") from exc

    title = None
    title_nodes = document.xpath("//title/text()")
    if title_nodes:
        title = " ".join(title_nodes[0].split())[:300]
    language = None
    html_nodes = document.xpath("//html")
    if html_nodes:
        language = (html_nodes[0].get("lang") or html_nodes[0].get("xml:lang") or "").strip() or None

    for bad in document.xpath("//script|//style|//noscript|//template|//svg|//nav|//aside|//footer"
                               "|//header|//form|//button|//*[contains(@class,'vector-toc')]"
                               "|//*[contains(@class,'mw-editsection')]"
                               "|//*[contains(@class,'navbox')]"
                               "|//*[contains(@class,'catlinks')]"
                               "|//*[contains(@class,'printfooter')]"
                               "|//*[contains(@class,'mw-jump-link')]"
                               "|//sup[contains(@class,'reference')]"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)
    for comment in document.xpath("//comment()"):
        # A comment can sit at the document root, where getparent() is None.
        parent = comment.getparent()
        if parent is not None:
            parent.remove(comment)

    root = document.xpath("//main") or document.xpath("//article") or document.xpath("//body")
    passages: list[dict[str, Any]] = []
    headings: list[tuple[str, str]] = []
    if not root:
        warnings.append("no body element; document may be empty")
        body_text = ""
    else:
        # Block-level extraction, not `text_content()`: whitespace is not a
        # document structure, and relying on blank lines merged whole articles
        # into one passage with no section to cite.
        selected = root[0].xpath(".//p | .//li | .//h1 | .//h2 | .//h3 | .//pre | .//blockquote")
        section = None
        section_blocks: dict[str, list[str]] = {}
        order: list[str] = []
        for node in selected:
            if any(ancestor.tag in ("p", "li") for ancestor in node.iterancestors()
                   if ancestor is not root[0]):
                continue  # nested markup inside an already-selected block
            text = " ".join((node.text_content() or "").split())
            if not text or len(text) < 40:
                continue
            if text.lower().startswith(("toggle the table of contents", "jump to content",
                                        "from wikipedia, the free encyclopedia")):
                continue
            if node.tag in ("h1", "h2", "h3"):
                headings.append((node.tag, text))
                section = text[:160]
                continue
            key = section or "body"
            if key not in section_blocks:
                section_blocks[key] = []
                order.append(key)
            section_blocks[key].append(text)
        body_text = "\n\n".join(block for key in order for block in section_blocks[key])[:400_000]
        for key in order:
            for chunk in _chunk_paragraphs("\n\n".join(section_blocks[key]),
                                           max_passages=max_passages):
                chunk["section"] = None if key == "body" else key
                passages.append(chunk)
                if len(passages) >= max_passages:
                    break
            if len(passages) >= max_passages:
                break
    language, method = _detect_language(language, body_text)
    return ExtractedDocument(
        mime="text/html", parser="lxml.html", parser_version=_lxml_version(),
        title=title, language=language, language_method=method, text=body_text,
        passages=passages, warnings=warnings,
        structure={"headings": [text for _, text in headings[:60]]},
    )


def _extract_pdf(resource: FetchedResource, *, max_passages: int) -> ExtractedDocument:
    import io

    from pypdf import PdfReader

    warnings: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(resource.body), strict=False)
        if reader.is_encrypted:
            raise AcquisitionError("extraction_failed", "encrypted pdf")
        pages = len(reader.pages)
        if pages > 400:
            warnings.append(f"pdf has {pages} pages; only the first 400 were read")
            pages = 400
        passages: list[dict[str, Any]] = []
        texts: list[str] = []
        title = None
        try:
            metadata_title = (reader.metadata or {}).get("/Title")
            title = str(metadata_title)[:300] if metadata_title else None
        except Exception:
            title = None
        for index in range(pages):
            try:
                page_text = reader.pages[index].extract_text() or ""
            except Exception as exc:  # a single damaged page must not lose the rest
                warnings.append(f"page {index + 1} unreadable: {type(exc).__name__}")
                continue
            texts.append(page_text)
            for chunk in _chunk_paragraphs(page_text, max_passages=max_passages):
                chunk["page"] = index + 1
                passages.append(chunk)
                if len(passages) >= max_passages:
                    break
            if len(passages) >= max_passages:
                warnings.append("passage limit reached; later pages not extracted")
                break
    except AcquisitionError:
        raise
    except Exception as exc:
        raise AcquisitionError("extraction_failed", f"pdf parse failed: {type(exc).__name__}") from exc
    text = "\n\n".join(texts)
    language, method = _detect_language(None, text)
    return ExtractedDocument(mime="application/pdf", parser="pypdf", parser_version=_pypdf_version(),
                             title=title, language=language, language_method=method, text=text,
                             passages=passages, warnings=warnings,
                             structure={"pages": pages})


def _extract_text(resource: FetchedResource, *, max_passages: int) -> ExtractedDocument:
    text = resource.body.decode("utf-8", errors="replace")
    if resource.content_type.endswith("json"):
        try:
            import json

            text = json.dumps(json.loads(text), indent=2, sort_keys=True)[:400_000]
        except ValueError:
            pass
    language, method = _detect_language(None, text)
    return ExtractedDocument(mime=resource.content_type or "text/plain", parser="text",
                             parser_version=PARSER_VERSION, title=None, language=language,
                             language_method=method, text=text,
                             passages=_chunk_paragraphs(text, max_passages=max_passages),
                             warnings=[])


def _chunk_paragraphs(text: str, *, max_passages: int, target: int = 1100) -> list[dict[str, Any]]:
    """Merge paragraphs into passages of roughly `target` characters.

    Chunk boundaries are structural (paragraph breaks), not token windows, so a
    citation can quote a complete sentence span. Chunks that are too short to
    carry meaning (navigation leftovers) are dropped and that is not reported as
    an error — it is normal extraction noise.
    """
    paragraphs = [" ".join(block.split()) for block in re.split(r"\n\s*\n|\r\n\s*\r\n", text or "")]
    paragraphs = [p for p in paragraphs if len(p) >= 40]
    passages: list[dict[str, Any]] = []
    buffer = ""
    for paragraph in paragraphs:
        if buffer and len(buffer) + len(paragraph) + 2 > target:
            passages.append({"text": buffer})
            buffer = paragraph
        else:
            buffer = f"{buffer}\n\n{paragraph}" if buffer else paragraph
        if len(passages) >= max_passages:
            break
    if buffer and len(passages) < max_passages:
        passages.append({"text": buffer})
    return passages[:max_passages]


_EN_STOPWORDS = frozenset("the of and to in is for with that as by on from are this be".split())


def _detect_language(declared: str | None, text: str) -> tuple[str | None, str]:
    """Report a language only with a stated method.

    A declared `lang` attribute is reported as `declared`. Otherwise a crude
    function-word ratio is used and labelled `heuristic` — it distinguishes
    English from clearly non-English text and is not a language identifier, so
    it must not be presented as one.
    """
    if declared:
        return declared[:16], "declared"
    words = re.findall(r"[A-Za-z']+", (text or "")[:4000].lower())
    if len(words) < 40:
        return None, "insufficient_text"
    ratio = sum(1 for word in words if word in _EN_STOPWORDS) / len(words)
    if ratio >= 0.18:
        return "en", "heuristic"
    return None, "heuristic_inconclusive"


def _lxml_version() -> str:
    try:
        from lxml import etree

        return f"lxml-{'.'.join(str(part) for part in etree.LXML_VERSION[:3])}"
    except Exception:  # pragma: no cover
        return "lxml"


def _pypdf_version() -> str:
    try:
        import pypdf

        return f"pypdf-{pypdf.__version__}"
    except Exception:  # pragma: no cover
        return "pypdf"


__all__ = ["AcquisitionError", "ExtractedDocument", "FetchedResource", "extract",
           "fetch_resource", "robots_allows"]
