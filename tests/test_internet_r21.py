"""R21 Internet Manager tests: connection binding, redirect policy, embeddings.

The DNS rebinding test is the important one. It does not mock the browser or
assert a config value: it runs a real HTTP server on loopback, feeds the
transport a resolver that answers differently on the second lookup, and proves
that the connection reached the first validated address and that no second
lookup happened.
"""

from __future__ import annotations

import http.server
import json
import socket
import threading

import pytest

from modules.internet import transport
from modules.internet.embeddings import (
    CONTRACT,
    EmbeddingClient,
    EmbeddingContractError,
)
from modules.internet.store import InternetStore


# ── policy ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("address,reason", [
    ("127.0.0.1", "loopback"),
    ("10.0.0.5", "private"),
    ("192.168.1.10", "private"),
    ("169.254.169.254", "link_local"),
    ("0.0.0.0", "unspecified"),
    ("224.0.0.1", "multicast"),
    ("203.0.113.20", "documentation_or_private"),
])
def test_address_policy_rejects_non_public_destinations(address, reason):
    allowed, why = transport.address_policy(address)
    assert allowed is False
    if reason == "documentation_or_private":
        assert why in ("private", "not_global", "reserved")
    else:
        assert why == reason


def test_address_policy_allows_public_unicast():
    assert transport.address_policy("93.184.216.34") == (True, "allowed")


def test_prepare_destination_blocks_metadata_address():
    with pytest.raises(transport.TransportError) as excinfo:
        transport.prepare_destination("http://169.254.169.254/latest/meta-data/")
    assert excinfo.value.code == "prohibited_destination"
    events = {event["event"]: event for event in excinfo.value.events}
    assert events["internet.destination_rejected"]["connection_established"] is False


# ── real loopback server ─────────────────────────────────────────────────
class _Handler(http.server.BaseHTTPRequestHandler):
    calls: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        type(self).calls.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/article")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/cross-host-redirect":
            self.send_response(302)
            self.send_header("Location", "http://internal.example.test/article")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"<html><title>Loopback article</title><p>" + b"x" * 200 + b"</p></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:  # silence the default stderr logging
        return


@pytest.fixture()
def loopback_server():
    _Handler.calls = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _loopback_policy(address: str):
    if address == "127.0.0.1":
        return True, "allowed"
    return transport.address_policy(address)


def test_fetch_pins_validated_address_and_verifies_peer(loopback_server):
    response = transport.fetch(f"http://127.0.0.1:{loopback_server}/article",
                               policy=_loopback_policy)
    assert response.status == 200
    assert b"Loopback article" in response.body
    assert response.connected_addresses == ["127.0.0.1"]
    event = response.security_events[-1]
    assert event["event"] == "internet.destination_validated"
    assert event["connection_binding_verified"] is True
    assert event["connected_address"] == "127.0.0.1"


def test_dns_rebinding_is_closed_by_single_resolution(loopback_server, monkeypatch):
    """A resolver that changes its answer must not redirect the connection."""
    answers = [("127.0.0.1",), ("10.9.9.9",)]
    calls: list[str] = []

    def resolver(host, port, **kwargs):
        calls.append(host)
        index = 0 if len(calls) == 1 else 1
        address = answers[min(index, len(answers) - 1)][0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    response = transport.fetch(f"http://rebind.example.test:{loopback_server}/article",
                               policy=_loopback_policy, resolver=resolver)
    assert response.status == 200
    assert response.connected_addresses == ["127.0.0.1"]
    assert calls == ["rebind.example.test"], "the host must be resolved exactly once"
    assert response.security_events[0]["resolved_addresses"] == ["127.0.0.1"]


def test_redirect_is_revalidated_and_rebound(loopback_server):
    response = transport.fetch(f"http://127.0.0.1:{loopback_server}/redirect",
                               policy=_loopback_policy)
    assert response.status == 200
    assert response.final_url.endswith("/article")
    assert response.redirects == [f"http://127.0.0.1:{loopback_server}/redirect"]
    assert len(response.security_events) == 2
    assert all(event["connection_binding_verified"] for event in response.security_events)
    assert _Handler.calls[:2] == ["/redirect", "/article"]


def test_redirect_to_prohibited_destination_is_refused(loopback_server, monkeypatch):
    def resolver(host, port, **kwargs):
        address = "127.0.0.1" if host.startswith("127.") else "10.4.4.4"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    with pytest.raises(transport.TransportError) as excinfo:
        transport.fetch(f"http://127.0.0.1:{loopback_server}/cross-host-redirect",
                        policy=_loopback_policy, resolver=resolver)
    assert excinfo.value.code == "prohibited_destination"
    assert "10.4.4.4" in excinfo.value.detail


def test_body_limit_is_enforced(loopback_server):
    with pytest.raises(transport.TransportError) as excinfo:
        transport.fetch(f"http://127.0.0.1:{loopback_server}/article",
                        policy=_loopback_policy, max_bytes=16)
    assert excinfo.value.code == "response_too_large"


# ── embedding contract validation ────────────────────────────────────────
IDENTITY = {
    "contract": CONTRACT, "model_id": "test-model", "model_version": "rev-1",
    "weights_sha256": "a" * 64, "dimensions": 8, "normalized": True,
    "dtype": "float32", "max_input_tokens": 512,
    "preprocessing_version": "niblit.e5-prefix/1", "distance_metric": "cosine",
    "runtime": "test", "tokenizer": "test", "ready": True,
    "algorithm": "transformer-sentence-embedding",
}


def _client() -> tuple[EmbeddingClient, object]:
    client = EmbeddingClient("http://127.0.0.1:1")
    address = client._parse_identity(IDENTITY)
    return client, address


def test_embedding_identity_requires_declared_fields():
    client = EmbeddingClient("http://127.0.0.1:1")
    broken = dict(IDENTITY)
    broken.pop("weights_sha256")
    with pytest.raises(EmbeddingContractError) as excinfo:
        client._parse_identity(broken)
    assert excinfo.value.code == "missing_weights_digest"


def test_embedding_batch_rejects_wrong_dimensions():
    client, identity = _client()
    body = {"contract": CONTRACT, "model_id": "test-model",
            "weights_sha256": "a" * 64, "dimensions": 8,
            "data": [{"index": 0, "embedding": [1.0, 0.0]}]}
    with pytest.raises(EmbeddingContractError) as excinfo:
        client._validate_batch(body, identity, expected=1)
    assert excinfo.value.code == "dimension_mismatch"


def test_embedding_batch_rejects_weight_change_and_unnormalised_vectors():
    client, identity = _client()
    changed = {"contract": CONTRACT, "model_id": "test-model",
               "weights_sha256": "b" * 64, "dimensions": 8,
               "data": [{"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0]}]}
    with pytest.raises(EmbeddingContractError) as excinfo:
        client._validate_batch(changed, identity, expected=1)
    assert excinfo.value.code == "weights_digest_changed"

    unnormalised = {"contract": CONTRACT, "model_id": "test-model",
                    "weights_sha256": "a" * 64, "dimensions": 8,
                    "data": [{"index": 0, "embedding": [1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]}]}
    with pytest.raises(EmbeddingContractError) as excinfo:
        client._validate_batch(unnormalised, identity, expected=1)
    assert excinfo.value.code == "not_normalized"


def test_embedding_batch_requires_every_index():
    client, identity = _client()
    body = {"contract": CONTRACT, "model_id": "test-model", "weights_sha256": "a" * 64,
            "dimensions": 8, "data": [{"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0]}]}
    with pytest.raises(EmbeddingContractError) as excinfo:
        client._validate_batch(body, identity, expected=2)
    assert excinfo.value.code == "incomplete_batch"


# ── vector index ─────────────────────────────────────────────────────────
def test_vector_index_is_keyed_by_model_identity(tmp_path):
    store = InternetStore(tmp_path / "internet.sqlite3")
    research = store.create_research(objective="vector test objective",
                                     request={"objective": "vector test objective"},
                                     budget={})
    source = store.add_source(research_id=research["research_id"], url="https://example.test/a",
                             canonical_url="https://example.test/a", domain="example.test",
                             status="extracted")
    document = store.add_document(source_id=source["source_id"], mime="text/html",
                                  parser="test", parser_version="1", title="t",
                                  language="en", text="alpha beta", warnings=[],
                                  retrieved_at=0.0)
    passages = store.add_passages(document["document_id"],
                                  [{"text": "alpha beta gamma"}, {"text": "delta epsilon"}])
    rows = [{"passage_id": passages[0]["passage_id"], "vector": [1.0, 0.0]},
            {"passage_id": passages[1]["passage_id"], "vector": [0.0, 1.0]}]
    written = store.put_vectors(rows, model_id="m1", model_version="v1",
                                weights_sha256="a" * 64, dimensions=2)
    assert written == 2
    hits = store.semantic_search([0.9, 0.1], model_id="m1", weights_sha256="a" * 64,
                                 dimensions=2, research_id=research["research_id"])
    assert [hit["passage_id"] for hit in hits] == [passages[0]["passage_id"],
                                                   passages[1]["passage_id"]]
    assert hits[0]["score"] > hits[1]["score"]
    other = store.semantic_search([0.9, 0.1], model_id="m2", weights_sha256="a" * 64,
                                  dimensions=2)
    assert other == [], "vectors from another model identity must not be compared"


def test_contract_schemas_validate():
    import jsonschema

    from modules.internet.embeddings import EmbeddingClient

    client = EmbeddingClient("http://127.0.0.1:1")
    identity = client._parse_identity(IDENTITY)
    schema = json.loads((__import__("pathlib").Path(__file__).resolve().parents[1]
                         / "contracts/niblit.embedding-1.schema.json").read_text("utf-8"))
    batch = {"contract": CONTRACT, "model_id": "test-model", "model_version": "rev-1",
             "weights_sha256": "a" * 64, "dimensions": 8, "normalized": True,
             "dtype": "float32", "preprocessing_version": "niblit.e5-prefix/1",
             "distance_metric": "cosine", "input_kind": "passage",
             "data": [{"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]}], "latency_ms": 1.0}
    jsonschema.validate(IDENTITY, schema)
    jsonschema.validate(batch, schema)
    assert identity.dimensions == 8
