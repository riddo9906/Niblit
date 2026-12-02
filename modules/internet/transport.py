"""Connection-bound HTTP acquisition: closes the DNS rebinding window.

R20 validated a URL's destination by resolving it and checking the addresses,
then handed the URL to `urllib`, which resolved the name **again**. Between the
two lookups a hostile resolver can answer differently and the connection lands
on a private address that validation never saw (time-of-check /
time-of-use). This module removes the second lookup entirely:

1. The URL is parsed and canonicalised (scheme, host, port, request target).
2. Every A/AAAA record is collected **once** per hop.
3. Every address is checked against the destination policy; the whole
   destination is refused if any address is prohibited, so "one bad record
   among good ones" cannot be used to slip through.
4. A socket is opened directly to the validated literal IP address —
   `socket.socket(...).connect((ip, port))` performs no name resolution.
5. The original hostname is preserved for the HTTP `Host` header and, for TLS,
   as the SNI/`server_hostname` used for certificate verification.
6. The accepted peer address is read back with `getpeername()` and must equal
   the pinned address; the decision is recorded as a security event.
7. Redirects, and therefore every retry, run the same procedure for the new
   destination.

Policy semantics follow the OWASP SSRF prevention guidance: deny loopback,
private, link-local, multicast, reserved, unspecified and otherwise non-global
addresses, and never accept a hostname merely because it parsed.

The module performs network I/O but holds no policy about caching, robots or
content types; those stay in `acquire` so there is one owner per concern.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_BYTES = 4_000_000
DEFAULT_MAX_REDIRECTS = 5
USER_AGENT = "NiblitResearch/1.0 (+https://niblit.local/research; contact=operator)"

Resolver = Callable[..., Any]


class TransportError(Exception):
    """A classified transport failure. `code` is stable for clients."""

    def __init__(self, code: str, detail: str, *, events: Iterable[dict[str, Any]] = ()) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.events = list(events)


def address_policy(address: str) -> tuple[bool, str]:
    """Classify one resolved address. Returns (allowed, reason).

    `ipaddress.is_global` already excludes private, loopback, link-local,
    multicast, reserved and documentation ranges; the explicit checks before it
    exist so the recorded reason names *why* rather than only "not global".
    """
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False, "not_an_ip_address"
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.is_loopback:
        return False, "loopback"
    if parsed.is_link_local:
        return False, "link_local"
    if parsed.is_multicast:
        return False, "multicast"
    if parsed.is_reserved:
        return False, "reserved"
    if parsed.is_unspecified:
        return False, "unspecified"
    if parsed.is_private:
        return False, "private"
    if not parsed.is_global:
        return False, "not_global"
    return True, "allowed"


@dataclass(frozen=True)
class Destination:
    """A validated destination, pinned to one literal address."""

    url: str
    scheme: str
    host: str
    port: int
    request_target: str
    resolved_addresses: tuple[str, ...]
    pinned_address: str
    family: int
    event: dict[str, Any] = field(default_factory=dict)


@dataclass
class TransportResponse:
    url: str
    final_url: str
    status: int
    headers: dict[str, str]
    body: bytes
    connected_addresses: list[str]
    redirects: list[str]
    security_events: list[dict[str, Any]]
    elapsed_ms: float

    @property
    def content_type(self) -> str:
        for name, value in self.headers.items():
            if name.lower() == "content-type":
                return value or ""
        return ""


def _canonicalise(url: str) -> tuple[str, str, int, str]:
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise TransportError("unsupported_scheme", f"{scheme or 'missing'} is not http(s)")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise TransportError("malformed_url", "no host component")
    if parts.username or parts.password:
        raise TransportError("malformed_url", "credentials in URL are not permitted")
    port = parts.port or (443 if scheme == "https" else 80)
    if not (1 <= port <= 65535):
        raise TransportError("malformed_url", f"invalid port {port}")
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    return scheme, host, port, target


def resolve_addresses(host: str, port: int, *, resolver: Resolver = socket.getaddrinfo) -> list[tuple[int, str]]:
    """All A/AAAA records for `host`, de-duplicated in resolver order.

    An IP literal resolves to itself without a DNS query, which is what makes
    the pinned connect literal-only.
    """
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise TransportError("unresolvable_destination", f"{host}: {exc}") from exc
    found: list[tuple[int, str]] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address = sockaddr[0]
        if (family, address) not in found:
            found.append((family, address))
    if not found:
        raise TransportError("unresolvable_destination", f"{host} has no address records")
    return found


def prepare_destination(url: str, *, resolver: Resolver = socket.getaddrinfo,
                        max_redirects: int = DEFAULT_MAX_REDIRECTS,
                        policy: Callable[[str], tuple[bool, str]] = address_policy) -> Destination:
    """Validate the URL host once and pin one literal address for the connect."""
    scheme, host, port, target = _canonicalise(url)
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise TransportError("prohibited_destination", "localhost is never a research destination")
    addresses = resolve_addresses(host, port, resolver=resolver)
    checked: list[dict[str, Any]] = []
    prohibited: list[dict[str, str]] = []
    for family, address in addresses:
        allowed, reason = policy(address)
        checked.append({"address": address, "family": "ipv6" if family == socket.AF_INET6 else "ipv4",
                        "allowed": allowed, "reason": reason})
        if not allowed:
            prohibited.append({"address": address, "reason": reason})
    if prohibited:
        raise TransportError(
            "prohibited_destination",
            f"{host} resolves to prohibited address(es): "
            + ", ".join(f"{item['address']} ({item['reason']})" for item in prohibited),
            events=[{
                "event": "internet.destination_rejected",
                "hostname": host,
                "resolved_addresses": [address for _family, address in addresses],
                "policy_result": "prohibited",
                "reason": prohibited[0]["reason"],
                "connection_established": False,
            }],
        )
    family, pinned = addresses[0]
    event = {
        "event": "internet.destination_validated",
        "hostname": host,
        "port": port,
        "resolved_addresses": [address for _family, address in addresses],
        "connected_address": pinned,
        "policy_result": "allowed",
        "policy_checks": checked,
        "connection_binding_verified": False,  # set after the peer check
    }
    return Destination(url=url, scheme=scheme, host=host, port=port, request_target=target,
                       resolved_addresses=tuple(address for _family, address in addresses),
                       pinned_address=pinned, family=family, event=event)


class _PinnedMixin:
    """Open the TCP connection to the validated literal address only."""

    pinned_address: str
    pinned_family: int
    peer_address: str = ""

    def _open_pinned(self) -> socket.socket:
        sock = socket.socket(self.pinned_family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            if self.pinned_family == socket.AF_INET6:
                sock.connect((self.pinned_address, self.port, 0, 0))
            else:
                sock.connect((self.pinned_address, self.port))
            peer = str(sock.getpeername()[0])
        except OSError:
            sock.close()
            raise
        if peer != self.pinned_address:
            sock.close()
            raise OSError(f"connected peer {peer} is not the validated address "
                          f"{self.pinned_address}")
        self.peer_address = peer
        return sock


class PinnedHTTPConnection(_PinnedMixin, http.client.HTTPConnection):
    def __init__(self, host: str, port: int, *, pinned_address: str, pinned_family: int,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        super().__init__(host, port, timeout=timeout)
        self.pinned_address = pinned_address
        self.pinned_family = pinned_family

    def connect(self) -> None:  # noqa: D401 - stdlib signature
        self.sock = self._open_pinned()


class PinnedHTTPSConnection(_PinnedMixin, http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, *, pinned_address: str, pinned_family: int,
                 timeout: float = DEFAULT_TIMEOUT,
                 context: ssl.SSLContext | None = None) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self.pinned_address = pinned_address
        self.pinned_family = pinned_family

    def connect(self) -> None:  # noqa: D401 - stdlib signature
        sock = self._open_pinned()
        # SNI and certificate verification use the hostname, never the IP.
        context = getattr(self, "_context", None) or ssl.create_default_context()
        self.sock = context.wrap_socket(sock, server_hostname=self.host)


def _header_map(headers: Mapping[str, str]) -> dict[str, str]:
    pairs = headers.items() if hasattr(headers, "items") else headers
    return {str(key).lower(): str(value) for key, value in pairs}


def fetch(url: str, *, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES,
          max_redirects: int = DEFAULT_MAX_REDIRECTS,
          headers: Mapping[str, str] | None = None,
          resolver: Resolver = socket.getaddrinfo,
          policy: Callable[[str], tuple[bool, str]] = address_policy,
          ssl_context: ssl.SSLContext | None = None,
          allowed_url: Callable[[str], tuple[bool, str]] | None = None) -> TransportResponse:
    """GET a public URL with every hop validated and connection-bound."""
    started = time.time()
    events: list[dict[str, Any]] = []
    connected: list[str] = []
    redirects: list[str] = []
    current = url
    hop_headers = {"User-Agent": USER_AGENT,
                   "Accept": "text/html,application/xhtml+xml,application/pdf,"
                             "text/plain;q=0.9,*/*;q=0.5",
                   "Accept-Encoding": "identity",
                   **{str(k): str(v) for k, v in (headers or {}).items()}}

    for hop in range(max_redirects + 1):
        if allowed_url is not None:
            permitted, reason = allowed_url(current)
            if not permitted:
                raise TransportError("blocked_destination", f"{reason} ({current})", events=events)
        destination = prepare_destination(current, resolver=resolver, policy=policy)
        event = dict(destination.event)
        events.append(event)

        connection: http.client.HTTPConnection
        if destination.scheme == "https":
            context = ssl_context or ssl.create_default_context()
            connection = PinnedHTTPSConnection(
                destination.host, destination.port, pinned_address=destination.pinned_address,
                pinned_family=destination.family, timeout=timeout, context=context)
        else:
            connection = PinnedHTTPConnection(
                destination.host, destination.port, pinned_address=destination.pinned_address,
                pinned_family=destination.family, timeout=timeout)
        try:
            connection.request("GET", destination.request_target, headers=hop_headers)
            response = connection.getresponse()
            status = response.status
            response_headers = _header_map(response.getheaders())
            # Record the binding for *every* hop, including redirects, before
            # deciding what the hop means.
            peer = getattr(connection, "peer_address", "")
            event["connection_binding_verified"] = bool(
                peer and peer == destination.pinned_address)
            if peer:
                connected.append(peer)
            if status in REDIRECT_STATUSES:
                location = response_headers.get("location", "")
                response.read(64 * 1024)
                if not location:
                    raise TransportError("invalid_redirect", f"{status} without Location",
                                         events=events)
                redirects.append(current)
                current = urllib.parse.urljoin(current, location)
                event["redirect_to"] = current
                continue
            if not (200 <= status < 300):
                raise TransportError("http_status", f"{status} for {current}", events=events)
            declared = response_headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise TransportError("response_too_large",
                                     f"content-length {declared} exceeds {max_bytes}",
                                     events=events)
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise TransportError("response_too_large", f"body exceeds {max_bytes} bytes",
                                     events=events)
            return TransportResponse(url=url, final_url=current, status=status,
                                     headers=response_headers, body=body,
                                     connected_addresses=connected, redirects=redirects,
                                     security_events=events,
                                     elapsed_ms=round((time.time() - started) * 1000, 1))
        except TransportError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise TransportError("network_failure", f"{type(exc).__name__}: {exc}",
                                 events=events) from exc
        finally:
            connection.close()

    raise TransportError("too_many_redirects",
                         f"exceeded {max_redirects} redirects for {url}", events=events)


__all__ = ["Destination", "PinnedHTTPConnection", "PinnedHTTPSConnection", "TransportError",
           "TransportResponse", "address_policy", "fetch", "prepare_destination",
           "resolve_addresses"]
